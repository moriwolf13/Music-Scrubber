"""Offline regression: unique leftover song after independent album mapping.
No captured audio or provider responses; never permission to import real files.
"""
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import lookup


class ResidualAlbumContextTests(TestCase):
    def album(self, *, count=5):
        tracks = []
        audits = []
        local = []
        for i in range(count):
            title = f'Original song {i+1}'
            rid = f'original-recording-{i+1}'
            path = Path(f'/fake-audio/source-{i+1}.flac')
            tracks.append({'disc': '1', 'number': str(i+1), 'title': title,
                           'recording_title': title, 'recording_id': rid,
                           'length': 200000})
            existing = {'path': path, 'title': (title,), 'artist': ('Synthetic Artist',),
                        'album': ('Synthetic Album',), 'track_number': (),
                        'track_total': (), 'disc_number': (), 'disc_total': ()}
            local.append(existing)
            details = {'id': rid, 'title': title,
                       'artist-credit-phrase': 'Synthetic Artist'}
            audits.append({'path': path, 'status': 'preliminary_match',
                           'details': details,
                           'assessment': {'status': 'verified', 'complete': True,
                                          'candidates': [], 'errors': []},
                           'evidence': {'fingerprint': {'duration': 200}},
                           'existing': existing})
        # One accepted song has no duration; whole-album-cohort cannot run,
        # but its exact recording ID still independently maps to the pressing.
        audits[0]['evidence']['fingerprint'] = {}
        # The last local song has no candidate, as in the real 14/15 report.
        audits[-1]['status'] = 'needs_review'
        audits[-1]['details'] = None
        audits[-1]['assessment'] = {'status': 'needs_review', 'complete': True,
                                   'candidates': [], 'errors': []}
        audits[-1]['evidence']['fingerprint']['duration'] = 200.30
        return tracks, audits, local

    def run_case(self, *, change=None):
        tracks, audits, local = self.album()
        if change:
            change(tracks, audits, local)
        with patch.object(lookup, 'get_release_tracklist', return_value=deepcopy(tracks)), \
             patch.object(lookup, '_musicbrainz_call', side_effect=AssertionError('No provider calls')), \
             patch.object(lookup, 'urlopen', side_effect=AssertionError('No URL calls')):
            return lookup.evaluate_release_candidate(audits, 'synthetic-release', local_tracks=local)

    def test_one_unique_near_exact_remainder_with_four_independent_anchors(self):
        result = self.run_case()
        self.assertEqual('complete', result['status'])
        self.assertEqual(5, len(result['matched']))
        self.assertEqual([], result['review'])
        self.assertIn('resolved_by_album_context', result['reasons'])
        self.assertNotIn('unresolved_recording_identity', result['reasons'])
        self.assertEqual(['/fake-audio/source-5.flac'], result['album_context_paths'])

    def test_wrong_source_title_does_not_create_identity(self):
        result = self.run_case(change=lambda _t,a,l: l[-1].update(title=('Unrelated music',)))
        self.assertEqual(4, len(result['matched']))
        self.assertIn('unresolved_recording_identity', result['reasons'])

    def test_distant_or_missing_audio_duration_does_not_create_identity(self):
        for duration in (201.1, None):
            with self.subTest(duration=duration):
                def change(_t,a,_l):
                    a[-1]['evidence']['fingerprint']['duration'] = duration
                result = self.run_case(change=change)
                self.assertEqual(4, len(result['matched']))

    def test_viable_competing_fingerprint_is_not_overruled_by_album(self):
        def change(_t,a,_l):
            a[-1]['assessment']['candidates'] = [{
                'recording_id': 'other-live', 'score': .98, 'status': 'verified',
                'details': {'id': 'other-live', 'title': 'Original song 5 (Live)'}}]
        result = self.run_case(change=change)
        self.assertEqual(4, len(result['matched']))

    def test_even_low_score_alternative_does_not_create_identity(self):
        def change(_t,a,_l):
            a[-1]['assessment']['candidates'] = [{
                'recording_id': 'unresolved-take', 'score': .70, 'status': 'probable',
                'details': {'id': 'unresolved-take', 'title': 'Original song 5'}}]
        result = self.run_case(change=change)
        self.assertEqual(4, len(result['matched']))

    def test_unidentified_single_without_other_anchors_stays_in_review(self):
        def change(_t,a,_l):
            for idx in range(4):
                a[idx]['status'] = 'needs_review'
                a[idx]['details'] = None
                a[idx]['assessment']['status'] = 'needs_review'
        result = self.run_case(change=change)
        self.assertNotEqual(5, len(result['matched']))

    def test_missing_provider_assessment_is_not_negative_evidence(self):
        result = self.run_case(change=lambda _t,a,_l: a[-1]['assessment'].update(complete=False))
        self.assertEqual(4, len(result['matched']))

    def test_catalog_duplicate_titles_cannot_resolve_the_remainder(self):
        def change(t,_a,_l):
            t[0]['title'] = t[-1]['title']
            t[0]['recording_title'] = t[-1]['recording_title']
        result = self.run_case(change=change)
        self.assertEqual(4, len(result['matched']))

    def test_material_version_conflicts_remain_review(self):
        result = self.run_case(change=lambda _t,_a,l: l[-1].update(title=('Original song 5 (Live)',)))
        self.assertEqual(4, len(result['matched']))

    def test_provider_error_stays_review(self):
        def change(_t,a,_l):
            a[-1]['assessment']['errors'] = [{'kind': 'provider-unavailable', 'retryable': True}]
        result = self.run_case(change=change)
        self.assertEqual(4, len(result['matched']))
        self.assertTrue(result['errors'])
