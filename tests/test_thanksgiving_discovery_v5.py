"""Thanksgiving v5: source-safe, online-discovery and one-song partial gates.

All test content is synthetic; the isolated runner forbids network and live data.
"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import audio
import lookup
import mixie
import review
import tag
from support import WorkspaceCase, make_audio, make_cover


class NamedAlbumDiscoveryTests(WorkspaceCase):
    def album(self, count=1, album_name='Album', artist='Artist'):
        folder = self.stage / 'Import' / album_name
        paths = [make_audio(folder / f'{index:02d}.flac',
                            album=album_name, artist=artist, albumartist=artist,
                            title=f'Song {index}', tracknumber=index, tracktotal=count,
                            discnumber=1, disctotal=1, date='2022', genre='Electro Swing')
                 for index in range(1, count + 1)]
        return {'album': album_name, 'tracks': [tag.read_track_metadata(p) for p in paths], 'folder': folder}

    @staticmethod
    def assessment(album):
        audits = []
        for index, local in enumerate(album['tracks'], 1):
            details = {'id': f'rec-{index}', 'title': f'Song {index}',
                       'artist-credit-phrase': 'Artist', 'release-list': []}
            audits.append({'path': local['path'], 'status': 'preliminary_match',
                           'details': details,
                           'assessment': {'status': 'verified', 'complete': True,
                                          'errors': [], 'candidates': [{
                                              'recording_id': f'rec-{index}',
                                              'status': 'verified', 'details': details,
                                              'reasons': []}]}})
        return audits

    @staticmethod
    def candidate(album, rid='named', *, total=4, track_position=1):
        remote = [{'disc': '1', 'number': str(number),
                   'recording_id': 'rec-1' if number == track_position else f'other-{number}',
                   'title': 'Song 1' if number == track_position else f'Other {number}'}
                  for number in range(1, total+1)]
        return {'release_id': rid, 'status': 'partial',
                'matched': {(1, track_position): album['tracks'][0]['path']},
                'missing': [x for x in remote if int(x['number']) != track_position],
                'review': [], 'reasons': ['missing_release_tracks'],
                'tracklist': remote, 'errors': []}

    @staticmethod
    def fake_meta(rid='named', *, album='Album', artist='Artist', kind='Album'):
        return {'release_id': rid, 'album': album, 'album_artist': artist,
                'release_type': kind, 'date': '2022'}

    def test_named_release_search_requires_exact_source_names(self):
        self.assertEqual(('Tapeworms - Single', 'Tapeworms'),
                         mixie._album_discovery_names('Tapeworms - Single'))
        self.assertEqual((), mixie._album_discovery_names('Unknown Album'))
        with patch.object(lookup, 'find_exact_album_releases', side_effect=[[], ['correct']]) as finder:
            self.assertEqual(['correct'], mixie._nominate_named_album_releases(
                'Tapeworms - Single', 'Artist', [{'assessment': {}}]))
        self.assertEqual(2, finder.call_count)

    def test_single_partial_is_audio_and_catalog_constrained(self):
        album = self.album()
        audits = self.assessment(album)
        candidate = self.candidate(album)
        with patch.object(lookup, 'get_release_metadata', return_value=self.fake_meta()):
            self.assertTrue(mixie._independent_named_single_partial(
                album, audits, candidate, {'provenance': {'source': 'managed'}}))
            self.assertFalse(mixie._independent_named_single_partial(
                album, audits, candidate, {'provenance': None}))
        with patch.object(lookup, 'get_release_metadata', return_value=self.fake_meta(artist='Wrong Artist')):
            self.assertFalse(mixie._independent_named_single_partial(
                album, audits, candidate, {'provenance': {'source': 'managed'}}))
        with patch.object(lookup, 'get_release_metadata', return_value=self.fake_meta(album='Wrong Album')):
            self.assertFalse(mixie._independent_named_single_partial(
                album, audits, candidate, {'provenance': {'source': 'managed'}}))
        audits[0]['assessment']['candidates'].append({
            'recording_id': 'live-recording', 'status': 'verified',
            'details': {'id': 'live-recording', 'title': 'Song 1 (Live)',
                        'disambiguation': 'live'}, 'reasons': []})
        with patch.object(lookup, 'get_release_metadata', return_value=self.fake_meta()):
            self.assertFalse(mixie._independent_named_single_partial(
                album, audits, candidate, {'provenance': {'source': 'managed'}}))

    def preview(self, album, *, audits=None, discovered=(), named=('named',),
                release=None, metadata=None, managed=True, other=None):
        audits = audits if audits is not None else self.assessment(album)
        release = release or self.candidate(album)
        metadata = metadata or self.fake_meta()
        inventory = {release['release_id']: release}
        if other is not None:
            inventory[other['release_id']] = other
        original = mixie.completion_source_manifest
        def source_manifest(issue):
            real = original(issue)
            return {**real, 'provenance': {'synthetic': True} if managed else None}
        with patch.object(mixie, 'completion_source_manifest', side_effect=source_manifest), \
             patch.object(audio, 'audit_tracks', return_value=audits), \
             patch.object(lookup, 'discover_release_candidates', return_value=list(discovered)), \
             patch.object(lookup, 'find_exact_album_releases', return_value=list(named)), \
             patch.object(lookup, 'evaluate_release_candidate',
                          side_effect=lambda audits, rid, **kw: inventory[rid]), \
             patch.object(lookup, 'get_release_metadata', return_value=metadata), \
             patch.object(lookup, 'common_release_metadata', return_value={
                 'album': metadata['album'], 'album_artist': metadata['album_artist'], 'date': '2022'}), \
             patch.object(mixie, 'select_album_art', return_value=make_cover()), \
             redirect_stdout(StringIO()) as stream:
            result = mixie.preview_album(album, 'OFFLINE', auto_mode=True)
            return result, stream.getvalue()

    def test_no_fingerprint_membership_can_use_exact_named_album_with_audio(self):
        album = self.album()
        plan, output = self.preview(album)
        self.assertTrue(plan['partial'])
        self.assertEqual('independently_verified_partial', plan['provenance'])
        self.assertIn('Exact named-album discovery nominated', output)
        self.assertEqual('named', plan['compatible_ids'][0])
        self.assertEqual(4, plan['release_totals']['album_total'])

    def test_unmanaged_and_nonmatching_catalog_are_not_authorized(self):
        album = self.album()
        for kwargs in ({'managed': False}, {'metadata': self.fake_meta(album='Elsewhere')},
                       {'metadata': self.fake_meta(artist='Someone Else')}):
            with self.subTest(kwargs=kwargs), self.assertRaises(review.AlbumReviewRequired):
                self.preview(album, **kwargs)

    def test_unidentified_file_does_not_inherit_named_release_identity(self):
        album = self.album()
        audit = self.assessment(album)
        audit[0].update(status='needs_review', details=None)
        audit[0]['assessment'].update(status='unidentified', candidates=[])
        with self.assertRaises(review.AlbumReviewRequired):
            self.preview(album, audits=audit)

    def test_competing_number_positions_always_require_review(self):
        album = self.album()
        first = self.candidate(album, rid='named', track_position=1)
        second = self.candidate(album, rid='alternate', track_position=2)
        with self.assertRaisesRegex(review.AlbumReviewRequired, 'position'):
            self.preview(album, discovered=['named', 'alternate'], named=[],
                         release=first, other=second)

    def test_real_evaluator_repairs_only_parent_total_not_original_source(self):
        """Exercise the actual release mapper, not just mocked mapping reports."""
        album = self.album()
        original_total = tag.read_track_metadata(album['tracks'][0]['path'])['track_total']
        audits = self.assessment(album)
        remote = self.candidate(album)['tracklist']
        original = mixie.completion_source_manifest
        def source_manifest(issue):
            return {**original(issue), 'provenance': {'synthetic': True}}
        with patch.object(mixie, 'completion_source_manifest', side_effect=source_manifest), \
             patch.object(audio, 'audit_tracks', return_value=audits), \
             patch.object(lookup, 'discover_release_candidates', return_value=[]), \
             patch.object(lookup, 'find_exact_album_releases', return_value=['named']), \
             patch.object(lookup, 'get_release_tracklist', return_value=remote), \
             patch.object(lookup, 'get_release_metadata', return_value=self.fake_meta()), \
             patch.object(lookup, 'common_release_metadata', return_value={
                 'album': 'Album', 'album_artist': 'Artist', 'date': '2022'}), \
             patch.object(mixie, 'select_album_art', return_value=make_cover()), \
             redirect_stdout(StringIO()):
            plan = mixie.preview_album(album, 'OFFLINE', auto_mode=True)
        self.assertTrue(plan['partial'])
        self.assertEqual(4, plan['release_totals']['album_total'])
        self.assertEqual(original_total, tag.read_track_metadata(album['tracks'][0]['path'])['track_total'])

    def test_bogus_single_label_is_not_parent_album_authority(self):
        album = self.album(album_name='Album - Single')
        candidate = self.candidate(album)
        with patch.object(lookup, 'get_release_metadata',
                          return_value=self.fake_meta(album='Album', kind='Album')):
            self.assertFalse(mixie._independent_named_single_partial(
                album, self.assessment(album), candidate,
                {'provenance': {'source':'managed'}}))
