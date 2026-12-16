"""Retain a corroborated performer without inventing a recording or edition ID."""
from unittest.mock import patch

import audio
import mixie
import mixie_recording_tags as labels
import sort
import tag
from test_recording_tag_corrections import recording, snapshot
from test_staged_completion import StagedFixture


class SourceCredits(StagedFixture):
    def setUp(self):
        super().setUp()
        self.local = recording('own', 'Open Road', 'Band', length='215000')
        self.rival = recording('other', 'Open Road (From “A Film”)', 'Tribute', length='211552')

    def audit(self, *, local=None, rival=None, scores=None):
        records = [local or self.local, rival or self.rival]
        audit = snapshot(records, scores)
        ev = audit['evidence']
        ev['fingerprint']['duration'] = 213.98
        audit['assessment'] = audio.assess_recording_candidates(
            ev['fingerprint'], ev['candidates'], ev['recordings'])
        audit['status'] = 'needs_review'
        return audit

    def supported(self, **kwargs):
        return labels.supported_source_credit(self.audit(**kwargs), 'Open Road', 'Band', 'Band')

    def test_artist_title_album_credit_and_clear_timing_lead_keep_local_tags(self):
        self.assertTrue(self.supported())
        self.assertTrue(self.supported(rival=dict(self.rival, title='Open Road')))
        self.assertFalse(self.supported(scores={'own': .96, 'other': .99}))
        self.assertFalse(self.supported(local=dict(self.local, length=None)))
        self.assertFalse(self.supported(local=dict(self.local, title='Another Song')))
        for change in (dict(length=215000), dict(length=214010), dict(length=215100),
                       dict(title='Other Song'), dict(title='Open Road (Demo)'),
                       dict(disambiguation='live'), dict(disambiguation='remastered 2005')):
            with self.subTest(change=change):
                self.assertFalse(self.supported(rival=dict(self.rival, **change)))

    def test_incomplete_or_unrelated_evidence_does_not_break_a_tie(self):
        audit = self.audit()
        for album_artist in ('Various Artists', 'Different', None):
            self.assertFalse(labels.supported_source_credit(audit, 'Open Road', 'Band', album_artist))
        for change in (dict(complete=False), dict(lookup_state='partial'), dict(matches=[])):
            with patch.dict(audit['evidence'], change):
                self.assertFalse(labels.supported_source_credit(audit, 'Open Road', 'Band', 'Band'))

    def test_source_plan_rechecks_the_evidence_without_claiming_a_catalog_identity(self):
        self.song('Drop', 'One.flac', 'Open Road (Single)', 'Band', 'Open Road', 'own')
        self.recordings.update(own=self.local, other=self.rival)
        self.alternatives['own'] = ['other', 'own']
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        with patch.object(audio, 'fingerprint_audio', return_value={
                'duration': 213.98, 'fingerprint': 'fixture:own'}):
            plan = mixie.preview_album(album, 'test', auto_mode=True)
        self.assertEqual(plan['source_confidence']['preserved_credits'], 1)
        self.assertEqual(plan['source_confidence']['independent_anchors'], 0)
        self.assertEqual(plan['identities'], {})
        self.assertFalse(plan['compatible_ids'])
        self.assertFalse(any(change['field'] in ('artist', 'title') for change in plan['proposals']))
        with patch.dict(plan['audits'][0]['evidence']['recordings']['other'], length=214000):
            with self.assertRaises(ValueError):
                mixie.test_album_plan(plan, album, auto=True, commit=True)
        self.assertFalse(sort.file_manifest(self.library))
        receipt = mixie.test_album_plan(plan, album, auto=True, commit=True)
        track, = self.library.rglob('*.flac')
        self.assertEqual(tag.read_track_metadata(track)['artist'], ('Band',))
        self.assertIsNone(next(iter(receipt.input_map.values()))['identity'])
