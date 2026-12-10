"""Source-first v8: descriptive album consistency never claims music identity.

All source paths are synthetic; no music or network is used. The full commit
regression on Steam Deck is required before a real auto-ingest run.
"""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import mixie_source_librarian as librarian


class SourceLibrarianTests(TestCase):
    def case(self, *, count=3):
        rows, audits = [], []
        for i in range(1, count + 1):
            path = Path(f'/fake-stage/SyntheticAlbum/{i:02d}.flac')
            rows.append(dict(path=path, album=('Synthetic Album',),
                             album_artist=(), artist=('Synthetic Artist',),
                             title=(f'Song {i}',), track_number=(f'{i}/{count}',),
                             track_total=(), disc_number=(), disc_total=(),
                             date=('2020-04-01',), genre=(),
                             track_total_sources={}, disc_total_sources={}))
            audits.append({'path': path, 'status': 'needs_review',
                           'details': None, 'assessment': {'status': 'unidentified', 'complete': True, 'errors': [], 'candidates': []}})
        return {'album': 'Synthetic Album', 'tracks': rows}, audits

    def plan(self, album, audits, manifest=None, art=None):
        manifest = manifest if manifest is not None else {'provenance': {'state': 'committed'}}
        art = {'data': b'synthetic-png', 'mime': 'image/png', 'source': 'cover.png'} if art is None else art
        with patch.object(librarian, '_unambiguous_local_art', return_value=art):
            return librarian.propose_source_album(album, audits, manifest, 'synthetic-fingerprint', Path('/fake-stage/SyntheticAlbum'))

    def test_named_single_rebases_inherited_parent_album_position(self):
        album, audits = self.case(count=1)
        album['album'] = 'Synthetic Song - Single'
        row = album['tracks'][0]
        row['album'] = ('Synthetic Song - Single',)
        row['title'] = ('Synthetic Song',)
        row['track_number'] = ('07/18',)
        row['track_total'] = ('18',)
        plan = self.plan(album, audits)
        self.assertIsNotNone(plan)
        self.assertEqual({(1, 1): row['path']}, plan['matched'])
        changes = {proposal['field']: proposal['value'] for proposal in plan['proposals']}
        self.assertEqual(1, changes['track_number'])
        self.assertEqual(1, changes['track_total'])
        self.assertEqual(1, plan['release_totals']['album_total'])
        self.assertFalse(plan['partial'])

    def test_named_single_parent_total_with_track_one_is_rebased(self):
        album, audits = self.case(count=1)
        album['album'] = 'Synthetic Song - Single'
        row = album['tracks'][0]
        row['album'] = ('Synthetic Song - Single',)
        row['title'] = ('Synthetic Song',)
        row['track_number'] = ('01/18',)
        plan = self.plan(album, audits)
        self.assertIsNotNone(plan)
        self.assertEqual([1], [p['value'] for p in plan['proposals']
                               if p['field'] == 'track_total'])
        self.assertFalse(any(p['field'] == 'track_number' for p in plan['proposals']))

    def test_different_song_or_parent_album_cannot_be_rebased(self):
        album, audits = self.case(count=1)
        row = album['tracks'][0]
        row['title'] = ('Synthetic Song',)
        row['track_number'] = ('07/18',)
        album['album'] = 'Entirely Different Song - Single'
        row['album'] = ('Entirely Different Song - Single',)
        self.assertIsNone(self.plan(album, audits))
        album['album'] = 'Synthetic Parent Album'
        row['album'] = ('Synthetic Parent Album',)
        self.assertIsNone(self.plan(album, audits))

    def test_named_single_credible_wrong_audio_remains_blocked(self):
        album, audits = self.case(count=1)
        album['album'] = 'Synthetic Song - Single'
        row = album['tracks'][0]
        row['album'] = ('Synthetic Song - Single',)
        row['title'] = ('Synthetic Song',)
        row['track_number'] = ('07/18',)
        audits[0]['assessment']['status'] = 'conflicting'
        audits[0]['assessment']['candidates'] = [{
            'status': 'probable', 'details': {'title': 'Other Song',
                                           'artist-credit-phrase': 'Synthetic Artist'}}]
        self.assertIsNone(self.plan(album, audits))

    def test_coherent_download_can_organize_without_catalog_recording_ids(self):
        album, audits = self.case()
        plan = self.plan(album, audits)
        self.assertEqual('source_consistent', plan['provenance'])
        self.assertEqual(3, len(plan['matched']))
        self.assertEqual([], plan['compatible_ids'])
        self.assertEqual({}, plan['identities'])
        self.assertEqual([('album_artist', 'Synthetic Artist')]*3,
                         [(p['field'], p['value']) for p in plan['proposals']])
        self.assertEqual(1, plan['release_totals']['disc_total'])
        self.assertEqual(3, plan['release_totals']['album_total'])

    def test_missing_totals_are_filled_from_complete_delivered_sequence(self):
        album, audits = self.case()
        for row in album['tracks']:
            row['track_number'] = (row['track_number'][0].split('/')[0],)
        plan = self.plan(album, audits)
        self.assertEqual(3, sum(p['field'] == 'track_total' for p in plan['proposals']))

    def test_genuine_compilation_artist_is_preserved(self):
        album, audits = self.case()
        for i,row in enumerate(album['tracks']):
            row['artist'] = (f'Fictional Band {i}',)
            row['album_artist'] = ('Various Artists',)
        plan = self.plan(album, audits)
        self.assertEqual('Various Artists', plan['_batch_common']['album_artist'])
        self.assertFalse(plan['proposals'])

    def test_missing_compilation_album_artist_uses_various_artists(self):
        album, audits = self.case(count=4)
        for i, row in enumerate(album['tracks']):
            row['artist'] = (f'Band {i}',)
        plan = self.plan(album, audits)
        self.assertEqual('Various Artists', plan['_batch_common']['album_artist'])
        self.assertEqual(4, sum(p['field'] == 'album_artist' for p in plan['proposals']))

    def test_dominant_lead_credit_wins_over_featured_guests(self):
        album, audits = self.case(count=5)
        for i, row in enumerate(album['tracks']):
            row['artist'] = ('Synthetic Artist feat. Guest ' + str(i),) if i < 4 else ('Another Band',)
        plan = self.plan(album, audits)
        self.assertEqual('Synthetic Artist', plan['_batch_common']['album_artist'])

    def test_partial_or_failed_provider_evidence_cannot_publish_source_album(self):
        album, audits = self.case()
        audits[0]['assessment'] = {
            'status': 'unidentified', 'complete': False,
            'errors': [{'code': 'musicbrainz_503', 'retryable': True}], 'candidates': []}
        self.assertIsNone(self.plan(album, audits))
        audits[0]['assessment'] = {
            'status': 'unidentified', 'complete': True,
            'errors': [], 'candidates': []}
        audits[0]['evidence'] = {
            'complete': False, 'lookup_state': 'partial',
            'errors': [{'code': 'transport_interrupted'}]}
        self.assertIsNone(self.plan(album, audits))

    def test_ambiguous_candidate_does_not_become_unknown_source_identity(self):
        album, audits = self.case()
        audits[0]['assessment']['status'] = 'conflicting'
        audits[0]['assessment']['candidates'] = [{
            'status': 'probable', 'details': {'id': 'live-alt'}}]
        self.assertIsNone(self.plan(album, audits))

    def test_low_confidence_suggestions_do_not_veto_source_preservation(self):
        album, audits = self.case()
        audits[0]['assessment']['status'] = 'needs_review'
        audits[0]['assessment']['candidates'] = [
            {'status': 'rejected', 'reasons': ['low_confidence']},
            {'status': 'low_confidence', 'details': {'title': 'Unrelated Song'}}]
        self.assertEqual('source_consistent', self.plan(album, audits)['provenance'])

    def test_credible_multi_candidate_same_source_label_may_preserve_audio(self):
        album, audits = self.case()
        audits[0]['assessment']['status'] = 'conflicting'
        audits[0]['assessment']['candidates'] = [
            {'status': 'probable', 'details': {'title': 'Song 1', 'artist-credit-phrase': 'Synthetic Artist'}},
            {'status': 'verified', 'details': {'title': 'Song 1', 'artist-credit-phrase': 'Synthetic Artist'}}]
        self.assertEqual('source_consistent', self.plan(album, audits)['provenance'])

    def test_credible_alternative_wrong_title_blocks_source_preservation(self):
        album, audits = self.case()
        audits[0]['assessment']['status'] = 'conflicting'
        audits[0]['assessment']['candidates'] = [
            {'status': 'probable', 'details': {'title': 'Entirely Different Song',
                                               'artist-credit-phrase': 'Synthetic Artist'}}]
        self.assertIsNone(self.plan(album, audits))

    def test_credible_alternative_wrong_artist_or_live_version_blocks(self):
        album, audits = self.case()
        audits[0]['assessment']['status'] = 'conflicting'
        audits[0]['assessment']['candidates'] = [
            {'status': 'verified', 'details': {'title': 'Song 1 (Live)',
                                               'artist-credit-phrase': 'Synthetic Artist'}}]
        self.assertIsNone(self.plan(album, audits))
        audits[0]['assessment']['candidates'] = [
            {'status': 'probable', 'details': {'title': 'Song 1',
                                               'artist-credit-phrase': 'Different Artist'}}]
        self.assertIsNone(self.plan(album, audits))

    def test_credible_unhydrated_candidates_stay_for_review(self):
        album, audits = self.case()
        audits[0]['assessment']['status'] = 'conflicting'
        audits[0]['assessment']['candidates'] = [
            {'status': 'probable', 'recording_id': 'some-other-pressing'}]
        self.assertIsNone(self.plan(album, audits))

    def test_independent_mismatched_song_rejects_source_shortcut(self):
        album, audits = self.case()
        audits[1].update(status='preliminary_match',
                         details={'id':'real-recording','title':'The Actual Song',
                                  'artist-credit-phrase':'Synthetic Artist'},
                         assessment={'status':'verified','complete':True, 'candidates': []})
        self.assertIsNone(self.plan(album, audits))

    def test_verified_alternative_mismatch_rejects_shortcut(self):
        album, audits = self.case()
        audits[1]['assessment']['candidates'] = [{'status': 'verified', 'details': {
            'id':'other-version','title':'Song 2 (Live)', 'artist-credit-phrase':'Synthetic Artist'}}]
        self.assertIsNone(self.plan(album, audits))

    def test_album_first_after_catalog_accepts_nonconflicting_verified_audio(self):
        album, audits = self.case()
        recording = {'id': 'audio-song-2', 'title': 'Song 2',
                     'artist-credit-phrase': 'Synthetic Artist'}
        audits[1].update(status='preliminary_match', details=recording,
                         assessment={'status': 'verified', 'complete': True,
                                     'errors': [], 'candidates': [
                                         {'status': 'verified', 'recording_id': 'audio-song-2',
                                          'details': recording, 'reasons': []}]})
        self.assertIsNone(self.plan(album, audits))
        with patch.object(librarian, '_unambiguous_local_art', return_value={
                'data': b'img', 'mime':'image/png', 'source':'cover.png'}):
            approved = librarian.propose_source_album(album, audits,
                {'provenance': {'state':'committed'}}, 'synthetic', Path('/fake-stage'),
                allow_preliminary=True)
        self.assertEqual('source_consistent', approved['provenance'])
        self.assertEqual({}, approved['identities'])

    def test_album_first_does_not_silently_approve_competing_recordings(self):
        album, audits = self.case()
        recording = {'id': 'studio', 'title':'Song 2',
                     'artist-credit-phrase':'Synthetic Artist'}
        audits[1].update(status='preliminary_match', details=recording,
                         assessment={'status':'verified', 'complete':True,
                                     'errors':[], 'candidates':[
                                         {'status':'verified', 'recording_id':'studio',
                                          'details':recording, 'reasons':[]},
                                         {'status':'probable', 'recording_id':'live',
                                          'details':{'id':'live','title':'Song 2 (Live)'},
                                          'reasons':['recording_duration_unavailable']}]})
        with patch.object(librarian, '_unambiguous_local_art', return_value={
                'data': b'img', 'mime':'image/png', 'source':'cover.png'}):
            self.assertIsNone(librarian.propose_source_album(album, audits,
                {'provenance': {'state':'committed'}}, 'synthetic', Path('/fake-stage'),
                allow_preliminary=True))

    def test_album_first_rejects_any_provider_failure(self):
        album, audits = self.case()
        recording = {'id':'audio-song-2','title':'Song 2',
                     'artist-credit-phrase':'Synthetic Artist'}
        audits[1].update(status='preliminary_match', details=recording,
                         assessment={'status':'verified','complete':True,
                                     'errors':[],'candidates':[]},
                         evidence={'complete':False,'lookup_state':'partial',
                                   'errors':[{'code':'musicbrainz_unavailable'}]})
        with patch.object(librarian, '_unambiguous_local_art', return_value={
                'data': b'img', 'mime':'image/png', 'source':'cover.png'}):
            self.assertIsNone(librarian.propose_source_album(album, audits,
                {'provenance': {'state':'committed'}}, 'synthetic', Path('/fake-stage'),
                allow_preliminary=True))

    def test_bad_positions_and_partial_sequences_defer(self):
        album, audits = self.case()
        album['tracks'][1]['track_number'] = ('1',)
        self.assertIsNone(self.plan(album, audits))
        album['tracks'][1]['track_number'] = ('4',)
        self.assertIsNone(self.plan(album, audits))

    def test_album_tag_disagreement_defers(self):
        album, audits = self.case()
        album['tracks'][2]['album'] = ('Different Album',)
        self.assertIsNone(self.plan(album, audits))

    def test_multiple_album_artists_defer(self):
        album, audits = self.case()
        album['tracks'][0]['album_artist'] = ('Someone Else',)
        album['tracks'][1]['album_artist'] = ('Synthetic Artist',)
        self.assertIsNone(self.plan(album, audits))

    def test_missing_art_or_managed_provenance_defers(self):
        album, audits = self.case()
        self.assertIsNone(self.plan(album, audits, art=False))
        self.assertIsNone(self.plan(album, audits, manifest={'provenance': None}))

    def test_duplicate_standalone_version_is_not_repackaged(self):
        album, audits = self.case()
        album['tracks'][1]['title'] = ('Song 1 (Single)',)
        self.assertIsNone(self.plan(album, audits))

    def test_short_unproven_delivery_without_totals_stays_for_review(self):
        album, audits = self.case(count=2)
        for row in album['tracks']:
            row['track_number'] = (row['track_number'][0].split('/')[0],)
        self.assertIsNone(self.plan(album, audits))

    def test_multidisc_structure_and_totals(self):
        album, audits = self.case(count=4)
        for i,row in enumerate(album['tracks']):
            row['disc_number'] = ('1' if i < 2 else '2',)
            row['track_number'] = (str(i % 2 + 1),)
        plan = self.plan(album, audits)
        self.assertEqual(2, plan['release_totals']['disc_total'])
        self.assertEqual({'1':2,'2':2}, plan['release_totals']['track_totals'])
        self.assertEqual(4, sum(p['field']=='disc_total' for p in plan['proposals']))
        self.assertEqual(4, sum(p['field']=='track_total' for p in plan['proposals']))

    def test_multidisc_missing_positions_defer(self):
        album, audits = self.case(count=4)
        album['tracks'][-1]['disc_number'] = ('2',)
        self.assertIsNone(self.plan(album, audits))

    def test_explicit_single_missing_number_and_total_default_to_one(self):
        album, audits = self.case(count=1)
        album['album'] = 'Synthetic Album - Single'
        album['tracks'][0]['album'] = ('Synthetic Album - Single',)
        album['tracks'][0]['track_number'] = ()
        plan = self.plan(album, audits)
        self.assertIsNotNone(plan)
        self.assertEqual({(1, 1)}, set(plan['matched']))
        self.assertEqual(1, plan['release_totals']['album_total'])
        self.assertIn(('track_number', 1), [(p['field'], p['value']) for p in plan['proposals']])
        self.assertIn(('track_total', 1), [(p['field'], p['value']) for p in plan['proposals']])

    def test_explicit_single_does_not_rewrite_invalid_existing_number(self):
        album, audits = self.case(count=1)
        album['album'] = 'Synthetic Album - Single'
        album['tracks'][0]['album'] = ('Synthetic Album - Single',)
        album['tracks'][0]['track_number'] = ('0',)
        self.assertIsNone(self.plan(album, audits))

    def test_unmarked_one_song_album_not_auto_promoted(self):
        album, audits = self.case(count=1)
        self.assertIsNone(self.plan(album, audits))
        album['album'] = 'Synthetic Album - Single'
        album['tracks'][0]['album'] = ('Synthetic Album - Single',)
        self.assertEqual('source_consistent', self.plan(album, audits)['provenance'])

# Integration with actual disposable codec bytes, working-copy tags, artwork,
# library planner and receipt. This runs only inside MIXIE's isolated suite.
from contextlib import redirect_stdout
from io import StringIO
import hashlib

from support import WorkspaceCase, make_audio, make_cover
import audio
import mixie
import lookup
import sort
import tag


class SourceLibrarianOutputTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.cover = make_cover()
        self.source = self.inbox / 'Synthetic-Catalog-Purchase' / 'Synthetic Album'
        self.source.mkdir(parents=True)
        (self.source / 'cover.png').write_bytes(self.cover['data'])
        for i in range(1, 4):
            make_audio(self.source / f'{i:02d}.flac',
                       artist='Synthetic Artist', album='Synthetic Album',
                       title=f'Song {i}', tracknumber=f'{i}/3',
                       date='2020-04-01')
        with redirect_stdout(StringIO()):
            sort.sort_inbox()
        albums = tag.group_staged_albums()
        self.assertEqual(1, len(albums))
        self.album = next(iter(albums.values()))
        self.before = {str(row['path']): hashlib.sha256(Path(row['path']).read_bytes()).digest()
                       for row in self.album['tracks']}
        self.stack.enter_context(patch.object(audio, 'audit_tracks', side_effect=self.audit))

    def audit(self, paths, *_args, **_kwargs):
        return [{'path': path, 'status': 'needs_review', 'details': None,
                 'assessment': {'status':'needs_review', 'complete': True, 'candidates': [], 'errors': []}}
                for path in paths]

    def test_catalog_rejection_can_defer_to_consistent_audio_source(self):
        # Actual on-disk album/cover and post-catalog fallback; do not simply
        # fabricate an accepted pre-constructed plan.
        def mixed_audit(paths, *_args, **_kwargs):
            results = self.audit(paths)
            chosen = results[0]
            chosen['status'] = 'preliminary_match'
            chosen['details'] = {'id':'supported-track-1',
                                 'title':'Song 1',
                                 'artist-credit-phrase':'Synthetic Artist'}
            chosen['assessment'] = {'status':'verified', 'complete': True,
                                    'candidates':[], 'errors':[]}
            return results
        not_supported = {'release_id':'not-our-album', 'status':'partial',
                         'matched':{}, 'missing':[], 'review':[], 'reasons':['missing_release_tracks'],
                         'tracklist':[], 'errors':[]}
        with (patch.object(audio, 'audit_tracks', side_effect=mixed_audit),
              patch.object(lookup, 'discover_release_candidates', return_value=['not-our-album']),
              patch.object(mixie, '_nominate_named_album_releases', return_value=[]),
              patch.object(lookup, 'evaluate_release_candidate', return_value=not_supported),
              redirect_stdout(StringIO())):
            plan = mixie.preview_album(self.album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        with redirect_stdout(StringIO()):
            receipt = mixie.test_album_plan(plan, self.album, commit=True, auto=True)
        self.assertEqual(3, len(receipt.input_map))
        for row in self.album['tracks']:
            self.assertEqual(self.before[str(row['path'])],
                             hashlib.sha256(Path(row['path']).read_bytes()).digest())

    def test_competing_catalog_editions_can_preserve_coherent_source_album(self):
        def mixed_audit(paths, *_args, **_kwargs):
            results = self.audit(paths)
            for number, result in enumerate(results, 1):
                result['status'] = 'preliminary_match'
                result['details'] = {'id':f'approved-{number}', 'title':f'Song {number}',
                                     'artist-credit-phrase':'Synthetic Artist'}
                result['assessment'] = {'status':'verified','complete':True,
                                        'candidates':[], 'errors':[]}
            return results
        matched = {(1, n): row['path'] for n, row in enumerate(self.album['tracks'], 1)}
        tracklist = [{'disc':1, 'number':n, 'recording_id':f'approved-{n}',
                      'title':f'Song {n}'} for n in range(1,4)]
        release = {'release_id':'candidate-1', 'status':'complete', 'matched':matched,
                   'tracklist':tracklist, 'errors':[], 'reasons':[], 'review':[], 'missing':[]}
        with (patch.object(audio, 'audit_tracks', side_effect=mixed_audit),
              patch.object(lookup, 'discover_release_candidates', return_value=['candidate-1']),
              patch.object(mixie, '_nominate_named_album_releases', return_value=[]),
              patch.object(lookup, 'evaluate_release_candidate', return_value=release),
              patch.object(lookup, 'compare_release_candidate_reports', return_value={
                  'status':'needs_review','reasons':['competing_album_recording_sequences']}),
              redirect_stdout(StringIO())):
            plan = mixie.preview_album(self.album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        self.assertTrue(plan['_source_after_catalog'])
        with redirect_stdout(StringIO()):
            receipt = mixie.test_album_plan(plan, self.album, commit=True, auto=True)
        self.assertEqual(3, len(receipt.input_map))
        self.assertEqual('source_consistent', receipt.evidence['provenance'])

    def test_source_consistent_complete_album_real_working_copies(self):
        with redirect_stdout(StringIO()):
            plan = mixie.preview_album(self.album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        with redirect_stdout(StringIO()):
            receipt = mixie.test_album_plan(plan, self.album, commit=True, auto=True)
        self.assertIsNotNone(receipt)
        self.assertEqual(3, len(receipt.input_map))
        for row in self.album['tracks']:
            self.assertEqual(self.before[str(row['path'])],
                             hashlib.sha256(Path(row['path']).read_bytes()).digest())
        outputs = [Path(path) for path in receipt if Path(path).suffix == '.flac']
        self.assertEqual(3, len(outputs))
        for output in outputs:
            metadata = tag.read_track_metadata(output)
            self.assertEqual(('Synthetic Artist',), metadata['album_artist'])
            self.assertEqual(('Synthetic Album',), metadata['album'])
            self.assertEqual({3}, tag.get_track_totals(metadata))
            self.assertEqual((), metadata['disc_number'])
            self.assertEqual(('Unknown',), metadata['genre'])
        self.assertGreaterEqual(len([path for path in receipt if Path(path).name == 'cover.png']), 1)
        self.assertEqual('source_consistent', receipt.evidence['provenance'])

    def test_source_consistent_normal_ingest_archives_and_cleans(self):
        import json
        import sys
        import zipfile
        from unittest.mock import patch
        import mixie_finalizer
        (self.script / '.mixie-import-first.json').write_text(json.dumps({
            'version': 1, 'mode': 'verified_library_first'}), encoding='utf-8')
        with (patch.object(sys, 'argv', ['mixie.py', '--allow-source-cleanup']),
              patch('builtins.input', side_effect=lambda prompt: '1' if 'Select an option' in prompt else 'n'),
              redirect_stdout(StringIO()) as output):
            mixie.main()
        report = output.getvalue()
        self.assertIn('Success: 1', report, report)
        self.assertIn('Verified and archived 1 album group(s)', report, report)
        self.assertFalse(self.source.parent.exists(), report)
        self.assertEqual([], mixie.load_review_queue(), report)
        self.assertEqual({}, mixie.load_completed_reviews(), report)
        originals = list((self.backup / 'Originals').rglob('*.zip'))
        library = list((self.backup / 'Library').rglob('*.zip'))
        self.assertEqual(1, len(originals), report)
        self.assertEqual(1, len(library), report)
        for path in originals + library:
            with zipfile.ZipFile(path) as archive_zip:
                self.assertIsNone(archive_zip.testzip(), report)
        imported = list(self.library.rglob('*.flac'))
        self.assertEqual(3, len(imported), report)
        for path in imported:
            self.assertEqual(('Unknown',), tag.read_track_metadata(path)['genre'])

    def test_independent_fingerprints_keep_the_catalog_verification_route(self):
        import lookup
        album = self.album
        paths = [row['path'] for row in album['tracks']]
        audits = [dict(path=path, status='preliminary_match',
                       details={'id': 'independent-' + str(index),
                                'title': f'Song {index}',
                                'artist-credit-phrase': 'Synthetic Artist'},
                       assessment={'status': 'verified', 'complete': True,
                                   'errors': [], 'candidates': []})
                  for index, path in enumerate(paths, 1)]
        with (patch.object(audio, 'audit_tracks', return_value=audits),
              patch.object(librarian, 'propose_source_album',
                           side_effect=AssertionError('Source shortcut displaced catalog proof')),
              patch.object(lookup, 'discover_release_candidates',
                           side_effect=ValueError('Catalog route reached'))):
            with self.assertRaisesRegex(ValueError, 'Catalog route reached'):
                with redirect_stdout(StringIO()):
                    mixie.preview_album(album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)

    def test_missing_all_track_totals_defaults_to_delivered_count(self):
        import copy
        album = copy.deepcopy(self.album)
        for row in album['tracks']:
            number, _total = tag.parse_track_number(row['track_number'])
            row['track_number'] = (str(int(number)),)
            row['track_total'] = ()
        self.assertFalse(any(tag.get_track_totals(row) for row in album['tracks']))
        with redirect_stdout(StringIO()):
            plan = mixie.preview_album(album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        self.assertEqual(3, plan['release_totals']['album_total'])
        self.assertEqual(3, sum(item['field'] == 'track_total' for item in plan['proposals']))

    def test_visually_equivalent_local_covers_are_accepted(self):
        from PIL import Image
        # Test artwork only: changing a staged file after provenance is pinned
        # must (correctly) make preview fail, so use the original Inbox folder.
        extra = self.source / 'front.jpg'
        Image.new('RGB', (64, 64), 'purple').save(extra, format='JPEG', quality=97)
        with patch.object(sort, 'scan_import_assets', return_value=[
                {'path': self.source / 'cover.png'}, {'path': extra}]):
            selected = librarian._unambiguous_local_art(self.album, self.source)
        self.assertIsNotNone(selected)
        self.assertEqual('image/png', selected['mime'])

    def test_change_after_preview_cannot_commit(self):
        with redirect_stdout(StringIO()):
            plan = mixie.preview_album(self.album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        path = Path(self.album['tracks'][0]['path'])
        with path.open('ab') as handle:
            handle.write(b'source-changed')
        with self.assertRaises((ValueError, RuntimeError)):
            with redirect_stdout(StringIO()):
                mixie.test_album_plan(plan, self.album, commit=True, auto=True)

class SourceLibrarianDefaultOutputTests(WorkspaceCase):
    """Release-agnostic defaults must survive a real codec/commit read-back."""

    def setUp(self):
        super().setUp()
        self.source = self.inbox / 'Complete-Download' / 'Uncataloged Album'
        self.source.mkdir(parents=True)
        cover = make_cover()
        (self.source / 'cover.png').write_bytes(cover['data'])
        for i in range(1, 4):
            tags = dict(artist='Synth Band', album='Uncataloged Album',
                        title=f'Track {i}', tracknumber=str(i), date='2026-01-01')
            if i <= 2:
                tags['genre'] = 'Synthwave'
            make_audio(self.source / f'{i:02d}.flac', **tags)
        with redirect_stdout(StringIO()):
            sort.sort_inbox()
        groups = tag.group_staged_albums()
        self.assertEqual(1, len(groups))
        self.album = next(iter(groups.values()))
        self.before = {str(row['path']): hashlib.sha256(Path(row['path']).read_bytes()).digest()
                       for row in self.album['tracks']}
        self.assertFalse(any(tag.get_track_totals(row) for row in self.album['tracks']))
        self.stack.enter_context(patch.object(audio, 'audit_tracks', side_effect=self.audit))

    def audit(self, paths, *_args, **_kwargs):
        return [{'path': path, 'status': 'needs_review', 'details': None,
                 'assessment': {'status': 'needs_review', 'complete': True,
                                'candidates': [], 'errors': []}}
                for path in paths]

    def test_missing_source_totals_and_genres_have_final_defaults(self):
        with redirect_stdout(StringIO()):
            plan = mixie.preview_album(self.album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        self.assertEqual(3, sum(p['field'] == 'track_total' for p in plan['proposals']))
        with redirect_stdout(StringIO()):
            receipt = mixie.test_album_plan(plan, self.album, commit=True, auto=True)
        audio_outputs = [Path(path) for path in receipt if Path(path).suffix == '.flac']
        self.assertEqual(3, len(audio_outputs))
        for output in audio_outputs:
            metadata = tag.read_track_metadata(output)
            self.assertEqual(('Synth Band',), metadata['album_artist'])
            self.assertEqual({3}, tag.get_track_totals(metadata))
            self.assertEqual(('Synthwave',), metadata['genre'])
            self.assertEqual((), metadata['disc_number'])
            self.assertEqual((), metadata['disc_total'])
        for row in self.album['tracks']:
            self.assertEqual(self.before[str(row['path'])],
                             hashlib.sha256(Path(row['path']).read_bytes()).digest())
        self.assertEqual('source_consistent', receipt.evidence['provenance'])

class SourceSingleFallbackOutputTests(WorkspaceCase):
    def test_named_single_parent_number_gets_final_local_number_and_total(self):
        source = self.inbox / 'Demo' / 'Synthetic Song - Single'
        source.mkdir(parents=True)
        (source / 'cover.png').write_bytes(make_cover()['data'])
        make_audio(source / 'Synthetic Song.flac', artist='Synthetic Artist',
                   album='Synthetic Song - Single', title='Synthetic Song',
                   tracknumber='07/18', date='2020-04-01')
        with redirect_stdout(StringIO()):
            sort.sort_inbox()
        album = next(iter(tag.group_staged_albums().values()))
        original = Path(album['tracks'][0]['path'])
        original_hash = hashlib.sha256(original.read_bytes()).digest()
        audits = [{'path': original, 'status': 'needs_review', 'details': None,
                   'assessment': {'status': 'unidentified', 'complete': True,
                                  'candidates': [], 'errors': []}}]
        with (patch.object(audio, 'audit_tracks', return_value=audits),
              redirect_stdout(StringIO())):
            plan = mixie.preview_album(album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        with redirect_stdout(StringIO()):
            receipt = mixie.test_album_plan(plan, album, commit=True, auto=True)
        outputs = [Path(path) for path in receipt if Path(path).suffix == '.flac']
        self.assertEqual(1, len(outputs))
        metadata = tag.read_track_metadata(outputs[0])
        self.assertEqual('01', tag.parse_track_number(metadata['track_number'])[0])
        self.assertEqual({1}, tag.get_track_totals(metadata))
        self.assertEqual(('Synthetic Artist',), metadata['album_artist'])
        self.assertEqual(('Unknown',), metadata['genre'])
        self.assertEqual((), metadata['disc_number'])
        self.assertEqual(original_hash, hashlib.sha256(original.read_bytes()).digest())

    def test_tagless_explicit_single_gets_number_total_artwork_without_source_changes(self):
        source = self.inbox / 'Demo' / 'Synthetic Song - Single'
        source.mkdir(parents=True)
        (source / 'cover.png').write_bytes(make_cover()['data'])
        make_audio(source / 'Synthetic Song.flac', artist='Synthetic Artist',
                   album='Synthetic Song - Single', title='Synthetic Song',
                   date='2020-04-01')
        with redirect_stdout(StringIO()):
            sort.sort_inbox()
        groups = tag.group_staged_albums()
        self.assertEqual(1, len(groups))
        album = next(iter(groups.values()))
        self.assertEqual(1, len(album['tracks']))
        original = Path(album['tracks'][0]['path'])
        checksum = hashlib.sha256(original.read_bytes()).digest()
        audits = [{'path': original, 'status': 'needs_review', 'details': None,
                   'assessment': {'status': 'unidentified', 'complete': True,
                                  'candidates': [], 'errors': []}}]
        with (patch.object(audio, 'audit_tracks', return_value=audits),
              redirect_stdout(StringIO())):
            plan = mixie.preview_album(album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertEqual('source_consistent', plan['provenance'])
        with redirect_stdout(StringIO()):
            receipt = mixie.test_album_plan(plan, album, commit=True, auto=True)
        self.assertEqual(checksum, hashlib.sha256(original.read_bytes()).digest())
        outputs = [Path(path) for path in receipt if Path(path).suffix == '.flac']
        self.assertEqual(1, len(outputs))
        metadata = tag.read_track_metadata(outputs[0])
        self.assertEqual('01', tag.parse_track_number(metadata['track_number'])[0])
        self.assertEqual({1}, tag.get_track_totals(metadata))
        self.assertEqual(('Synthetic Artist',), metadata['album_artist'])
        self.assertEqual(('Unknown',), metadata['genre'])
        self.assertEqual((), metadata['disc_number'])
