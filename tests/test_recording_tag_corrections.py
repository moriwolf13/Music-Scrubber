"""Recording-level labels through the normal scanner, disposable tags and final library."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import sys
from unittest.mock import patch
import zipfile

from mutagen import File

import audio
import lookup
import mixie
import mixie_archive_layout as layout
import mixie_library_merge as merge
import mixie_recording_tags as labels
import review
import sort
import tag
from support import WorkspaceCase, make_audio, make_cover


def recording(identifier, title, artist, **extra):
    return dict({'id': identifier, 'title': title, 'artist-credit-phrase': artist,
                 'length': 150, 'release-list': []}, **extra)


def snapshot(records, scores=None):
    scores = scores or {r['id']: 1.0 for r in records}
    fp = {'duration': .15, 'fingerprint': 'offline-test'}
    matches = [{'score': strength, 'recordings': [{'id': key}]} for key, strength in scores.items()]
    evidence = {'fingerprint': fp, 'matches': matches, 'candidates': scores,
                'recordings': {r['id']: r for r in records},
                'lookup_state': 'complete', 'complete': True, 'errors': []}
    check = audio.assess_recording_candidates(fp, scores, evidence['recordings'])
    return {'status': 'preliminary_match' if check['status'] == 'verified' else 'needs_review',
            'details': check['details'], 'evidence': evidence, 'assessment': check}


class RecordingTagTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.log = StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.object(mixie, '_nominate_named_album_releases', return_value=[]))
        self.stack.enter_context(patch.object(lookup, 'discover_release_candidates', return_value=[]))
        self.stack.enter_context(patch.object(mixie, '_catalog_genre_hint', return_value=None))
        self.records = []
        self.stack.enter_context(patch.object(audio, 'fingerprint_audio',
            return_value={'duration': .15, 'fingerprint': 'offline-test'}))
        self.stack.enter_context(patch.object(audio, 'identify_audio', side_effect=lambda *args:
            [{'score': .99, 'recordings': [{'id': r['id']} for r in self.records]}]))
        self.stack.enter_context(patch.object(lookup, 'get_recording_details',
            side_effect=lambda key: next(r for r in self.records if r['id'] == key)))
        self.cover = make_cover()['data']
        (self.script / '.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def delivery(self, title, artist, album, filename, position='1/1'):
        folder = self.inbox / 'Download' / album
        path = make_audio(folder / filename, title=title, artist=artist, album=album, tracknumber=position)
        (folder / 'cover.png').write_bytes(self.cover)
        return path

    def staged(self):
        sort.sort_inbox()
        album, = tag.group_staged_albums().values()
        return album

    def run_example(self, album, old, new, field):
        source = album['tracks'][0]['path']
        before = sort.file_checksum(source)
        plan = mixie.preview_album(album, 'test', auto_mode=True)
        change, = [p for p in plan['proposals'] if p.get('source') == labels.SOURCE and p['field'] == field]
        self.assertEqual((old, new), (change['previous'], change['value']))
        mixie.test_album_plan(plan, album, auto=True, preserve_staged_backup=False)
        self.assertEqual([], list(self.library.rglob('*')))
        receipt = mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        output, = [Path(name) for name in receipt if Path(name).suffix == source.suffix]
        self.assertEqual((new,), tag.read_track_metadata(output)[field])
        self.assertEqual((old,), tag.read_track_metadata(source)[field])
        self.assertTrue(merge.identical_encoded_audio(source, output))
        self.assertEqual(before, sort.file_checksum(source))
        entry, = [r for r in receipt.evidence['recording_tag_corrections'] if r['field'] == field]
        self.assertEqual((old, new, sorted(r['id'] for r in self.records)),
                         (entry['old'], entry['new'], entry['recording_ids']))
        self.assertIsNone(next(iter(receipt.input_map.values()))['identity'])
        return output, plan

    def test_soundtrack_qualifier_rewrites_id3_title_and_filename(self):
        old, new = 'Welcome To The Internet (From "Inside")', 'Welcome to the Internet'
        self.records = [recording('bo', new, 'Bo Burnham')]
        original = self.delivery(old, 'Bo Burnham', old + ' - Single', 'export.mp3', '14/20')
        output, plan = self.run_example(self.staged(), old, new, 'title')
        self.assertEqual('01 - ' + new + '.mp3', output.name)
        self.assertEqual((old,), tag.read_track_metadata(original)['title'])
        self.assertEqual({1}, tag.get_track_totals(tag.read_track_metadata(output)))
        self.assertIn((original.name, 'title', old, new), plan['_verified_changes'])

    def test_feature_credit_becomes_canonical_artist_without_selecting_a_recording_id(self):
        title, old = "Chippin' in", 'Samurai feat. Refused'
        release = {'id': 'single', 'title': title, 'status': 'Official', 'release-group': {'primary-type': 'Single'}}
        self.records = [recording(key, title, 'SAMURAI', **{'release-list': [release]}) for key in ('one','two')]
        self.stack.enter_context(patch.object(lookup,'get_release_metadata',return_value={
            'release_id':'single','release_type':'Single','album':title,'status':'Official','album_artist':'SAMURAI'}))
        tracks = lookup.ReleaseTracklist()
        tracks.append({'disc':'1','number':'1','recording_id':'one','title':title})
        self.stack.enter_context(patch.object(lookup,'get_release_tracklist',return_value=tracks))
        self.delivery(title, old, title, 'track.flac')
        output, plan = self.run_example(self.staged(), old, 'SAMURAI', 'artist')
        self.assertEqual('SAMURAI', output.parent.parent.name)
        self.assertEqual(('SAMURAI',), tag.read_track_metadata(output)['album_artist'])
        self.assertFalse(plan['partial'])

    def test_unanimous_punctuation_and_casing_reaches_flac(self):
        self.records = [recording('r', 'Rule #4: Fish in a Birdcage', 'Fish in a Birdcage')]
        self.delivery('Rule #4 - Fish in a Birdcage', 'fish in a birdcage', 'Rule Book', 'four.flac', '4/9')
        output, _ = self.run_example(self.staged(), 'Rule #4 - Fish in a Birdcage',
                                     'Rule #4: Fish in a Birdcage', 'title')
        self.assertEqual(('Fish in a Birdcage',), tag.read_track_metadata(output)['artist'])

    def test_explicitly_documented_guest_can_move_from_title_to_track_credit(self):
        self.records = [recording('r', 'Mighty', 'Caravan Palace feat. JFTH')]
        self.delivery('Mighty (feat JFTH)', 'Caravan Palace', 'Robot Face', 'mighty.flac', '7/11')
        output, _ = self.run_example(self.staged(), 'Caravan Palace', 'Caravan Palace feat. JFTH', 'artist')
        self.assertEqual(('Mighty',), tag.read_track_metadata(output)['title'])

    def test_wrong_recording_versions_joint_leads_other_artists_and_edits_stay_in_review(self):
        for original, performer, title, credit, disambiguation in (
            ('Suburbia Overture', 'Will Wood', 'Blue Velvet Reboot (Suburbia Overture 2024 edit)', 'Will Wood', ''),
            ('Same (Song Only)', 'Singer', 'Same', 'Singer', ''),
            ('Same', 'Singer', 'Same', 'Singer', 'live at the Garden'),
            ('Same (Paris Remix)', 'Singer', 'Same (London Remix)', 'Singer', ''),
            ('Same', 'Singer & Other', 'Same', 'Singer', ''),
            ('Same', 'Singer feat. Guest', 'Same', 'Unrelated', ''),
            ('Same', 'Singer feat. A', 'Same', 'Singer feat. B', ''),
            ('Different Song', 'Singer', 'Same', 'Singer', ''),
        ):
            with self.subTest(title=title, performer=performer, original=original):
                audit = snapshot([recording('r', title, credit, disambiguation=disambiguation)])
                self.assertIsNone(labels.supported_labels(audit, original, performer, 'Album'))

    def test_incomplete_low_confidence_missing_duration_and_disagreement_cannot_replace(self):
        a = recording('a','Track','Lead')
        b = recording('b','Track','Other')
        cases = [snapshot([a, b]), snapshot([a], {'a': .7}), snapshot([a], {'a': 1., 'missing': .99}),
                 snapshot([{**a, 'length': None}]), snapshot([{**a, 'length': 60000}])]
        base = snapshot([a])
        for key, val in [('lookup_state','partial'), ('complete',False), ('candidates',{'a':.8}),
                         ('matches',[]), ('fingerprint',{})]:
            audit = deepcopy(base)
            audit['evidence'][key] = val
            cases.append(audit)
        for case in cases:
            self.assertIsNone(labels.supported_labels(case, 'Track', 'Lead feat. Guest', 'Album'))
        self.assertIsNotNone(labels.supported_labels(snapshot([a,b], {'a': .99, 'b': .5}),
                                                     'Track', 'Lead feat. Guest', 'Album'))

    def test_verified_primary_alias_and_unique_artist_plus_parent_support_genuine_mistag(self):
        japanese = recording('r', 'Murders', 'ミラクルミュージカル', **{'artist-credit': [
            {'name': 'ミラクルミュージカル', 'artist': {'name': 'ミラクルミュージカル',
             'alias-list':[{'alias':'Miracle Musical'}]}}]})
        self.assertIsNotNone(labels.supported_labels(snapshot([japanese]), 'Murders', 'Miracle Musical', 'Hawaii: Part II'))
        named = recording('a', 'Real Song', 'Lead', **{'release-list': [{'id':'release','title':'The Album'}]})
        self.assertIsNotNone(labels.supported_labels(snapshot([named]), 'Different Song', 'Lead', 'The Album'))
        self.assertIsNone(labels.supported_labels(snapshot([named]), 'Different Song', 'Lead', 'Elsewhere'))
        second = {**named, 'id':'b'}
        self.assertIsNone(labels.supported_labels(snapshot([named,second]), 'Different Song', 'Lead', 'The Album'))

    def test_missing_timing_needs_positive_named_release_and_matching_local_labels(self):
        record = recording('r', 'Song', 'GROUP', length=None, **{'release-list': [{'id':'release','title':'Set'}]})
        audit = snapshot([record])
        proof = labels.supported_labels(audit, 'Song', 'Group feat. Guest', 'Set')
        self.assertEqual('fingerprint_and_named_release', proof['basis'])
        self.assertIsNone(labels.supported_labels(audit, 'Song', 'Group feat. Guest', 'Another Album'))
        self.assertIsNone(labels.supported_labels(audit, 'Another Song', 'GROUP', 'Set'))

    def test_typographical_disagreement_preserves_that_field_and_resolves_unanimous_credit(self):
        audit = snapshot([recording('a',"Light's On", 'GROUP'), recording('b',"Light’s On", 'GROUP')])
        proof = labels.supported_labels(audit, "Light’s On", 'Group feat. Guest', 'Set')
        self.assertEqual(("Light’s On", 'GROUP'), (proof['title'], proof['artist']))

    def test_unsettled_single_still_displays_the_supported_credit_and_keeps_source(self):
        self.records = [recording(key,'Signal','GROUP') for key in ('a','b')]
        original = self.delivery('Signal','Group feat. Guest','Signal','signal.flac','1/1')
        album = self.staged()
        with self.assertRaisesRegex(review.AlbumReviewRequired, 'confirm its release type'):
            mixie.preview_album(album,'test',auto_mode=True)
        report = self.log.getvalue()
        self.assertIn('Supported track tag changes await album verification', report)
        self.assertIn('Group feat. Guest', report)
        self.assertIn('GROUP', report)
        self.assertEqual(('Group feat. Guest',), tag.read_track_metadata(original)['artist'])

    def test_truncated_and_maxi_single_tracklists_cannot_establish_one_track_release(self):
        item = {'disc':'1','number':'1','recording_id':'a','title':'Signal'}
        remote = lookup.ReleaseTracklist()
        remote.append(item)
        meta = {'release_id':'s','release_type':'Single','status':'Official','album':'Signal','album_artist':'GROUP'}
        proof = {'ids':['a','b'],'title':'Signal','artist':'GROUP','named_releases':['s']}
        with patch.object(lookup,'get_release_metadata',return_value=meta), patch.object(lookup,'get_release_tracklist',return_value=remote):
            remote.complete = False
            self.assertIsNone(labels.official_single(proof,'Signal'))
            remote.complete = True
            remote.append({**item, 'number':'2'})
            self.assertIsNone(labels.official_single(proof,'Signal'))
            remote.pop()
            self.assertEqual('s', labels.official_single(proof,'Signal'))

    def test_partial_catalog_authority_binds_recording_and_each_exact_field(self):
        audit = snapshot([recording('r','Signal','GROUP')])
        row = {'path':self.stage/'file.flac', 'title':('Signal',), 'artist':('Group ft. Guest',), 'album':('Set',)}
        identity = {'recording_id':'r','artist':'GROUP','title':'Signal','verified':True}
        change, = labels.track_corrections(row, audit, identity)
        self.assertEqual(('artist','GROUP'),(change['field'],change['value']))
        for wrong in ({'recording_id':'wrong'}, {'artist':'Group'}, {'verified':False}, {'user_approved':True}):
            self.assertEqual([], labels.track_corrections(row, audit, {**identity,**wrong}))

    def test_forged_target_or_changed_provider_snapshot_cannot_commit(self):
        self.records = [recording('r','Song','GROUP')]
        self.delivery('Song', 'Group feat. Guest', 'EP', 'track.flac', '2/3')
        album = self.staged()
        good = mixie.preview_album(album, 'test', auto_mode=True)
        for alter in ('value','evidence'):
            plan = deepcopy(good)
            if alter == 'value':
                next(p for p in plan['proposals'] if p.get('source') == labels.SOURCE)['value'] = 'Forged'
            else:
                plan['audits'][0]['evidence']['recordings']['r']['artist-credit-phrase'] = 'Unrelated'
            with self.assertRaisesRegex(ValueError, 'evidence changed'):
                mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        self.assertEqual([], list(self.library.rglob('*')))

    def test_same_audio_library_reuse_must_contain_the_promised_tag(self):
        self.records = [recording('r','Song','GROUP')]
        self.delivery('Song', 'Group feat. Guest', 'Song - Single', 'track.flac', '1/1')
        album = self.staged()
        plan = mixie.preview_album(album, 'test', auto_mode=True)
        receipt = mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        output, = [Path(n) for n in receipt if n.endswith('.flac')]
        old = File(output)
        old['artist'] = ['Old label']
        old.save()
        pinned = sort.file_checksum(output)
        with patch.object(mixie, '_receipt_protected_destinations', return_value={str(output): {pinned.hex()}}):
            with self.assertRaisesRegex(RuntimeError, 'Recording tag verification failed'):
                mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        self.assertEqual(pinned, sort.file_checksum(output))
        self.assertEqual(('Old label',), tag.read_track_metadata(output)['artist'])

    def test_named_queue_preview_only_checks_selected_album_and_keeps_sources_and_queue(self):
        title = 'Welcome to the Internet'
        original = self.delivery(title+' (From "Inside")','Bo Burnham', 'Inside Single - Single', 'track.mp3')
        self.records = [recording('r', title, 'Bo Burnham')]
        album = self.staged()
        issue = mixie._album_issue(album)
        issue.update(source_fingerprint=mixie.review_fingerprint(issue))
        queue = [issue, {**issue, 'album':'Another Album'}]
        original_hash = sort.file_checksum(original)
        before = deepcopy(queue)
        with patch.object(mixie,'load_review_queue',return_value=queue), patch.object(mixie,'is_library_import_verified',return_value=False):
            with patch.object(sys, 'argv', ['mixie.py', '--check-pending', issue['album']]):
                result = mixie._main()
            self.assertEqual(dict(attempted=1,verified=1,protected=0,deferred=0), result, self.log.getvalue())
            with self.assertRaisesRegex(ValueError, 'absent from the active'):
                mixie.retry_pending_albums(preview_only=True, album_names=['Missing'])
        self.assertEqual(before, queue)
        self.assertEqual(original_hash, sort.file_checksum(original))
        self.assertEqual([], list(self.library.rglob('*')))

    def test_auto_ingest_archives_original_and_corrected_artist_then_clears_queue(self):
        self.records = [recording('r','Song','GROUP')]
        original = self.delivery('Song','Group feat. Guest','Game Score','song.flac','2/5')
        prior = original.read_bytes()
        layout.activate(self.backup)
        with patch.object(sys,'argv',['mixie.py']), patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}):
            mixie._main('1')
        output, = self.library.rglob('*.flac')
        self.assertEqual(('GROUP',), tag.read_track_metadata(output)['artist'])
        self.assertFalse(list((self.backup/'Originals').rglob('*.zip')))
        for group, data in [('Library',output.read_bytes())]:
            zpath, = (self.backup/group).rglob('*.zip')
            with zipfile.ZipFile(zpath) as z:
                member, = [n for n in z.namelist() if n.endswith('.flac')]
                self.assertEqual(data,z.read(member))
        self.assertEqual([],mixie.load_review_queue())
        self.assertIn('Group feat. Guest',self.log.getvalue())
        self.assertFalse(original.exists())


from test_final_metadata_stabilization import _ProviderCase
import test_final_metadata_stabilization as provider_fixtures


class CatalogRecordingTagTests(_ProviderCase):
    def check_mapped_album(self, supplied, expected_provenance):
        album_name, artist = 'Neon City', 'GROUP'
        canonical = ['Signal', 'Glass', 'Pulse', 'Sky']
        count = iter(canonical)
        encode = provider_fixtures.make_audio
        def downloaded(path, **fields):
            fields.update(album=album_name, albumartist=artist, title=next(count), artist='Group feat. Guest')
            return encode(path, **fields)
        with patch.object(provider_fixtures,'make_audio',side_effect=downloaded):
            album, paths, originals = self.fixture(album_name,'flac',sizes=(4,),supplied=supplied,
                titles={(1,n):song for n,song in enumerate(canonical,1)}, artist=artist, numbering='correct')
        self.releases[next(iter(self.releases))]['status'] = 'Official'
        with redirect_stdout(StringIO()):
            plan = mixie.preview_album(album,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
            self.assertEqual(expected_provenance,plan['provenance'])
            receipt = mixie.test_album_plan(plan, album, commit=True, auto=True)
        self.assertEqual(len(paths), len(receipt.evidence['recording_tag_corrections']))
        for entry in receipt.input_map.values():
            self.assertEqual((artist,), tag.read_track_metadata(entry['destination'])['artist'])
        for p, digest in originals.items():
            self.assertEqual(digest,provider_fixtures.sha(p))
            self.assertEqual(('Group feat. Guest',),tag.read_track_metadata(p)['artist'])

    def test_partial_release_rewrites_existing_track_artist(self):
        self.check_mapped_album({(1,1),(1,2),(1,3)},'independently_verified_partial')

    def test_complete_release_uses_same_artist_correction_and_receipt(self):
        self.check_mapped_album(None,'independently_verified')
