"""Audio-first fuzzy release shortlist (all synthetic, fully offline)."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import lookup


def release(rid, *, title='Album', artist='Artist', status='Official', count=None,
            digital=None, durations=None):
    row = {'id': rid, 'title': title, 'artist-credit-phrase': artist, 'status': status}
    if count is not None:
        medium = {'track-count': count}
        if digital is not None:
            medium['format'] = 'Digital Media' if digital else 'CD'
        if durations:
            medium['track-list'] = [{'length': str(int(t * 1000))} for t in durations]
        row['medium-list'] = [medium]
    return row


def audits(rows, *, durations=()):
    result = []
    for i, collection in enumerate(rows):
        details = {'id': f'rec-{i}', 'release-list': collection}
        item = {'path': Path(f'/test/source-{i}.flac'), 'status': 'preliminary_match',
                'details': details, 'assessment': {'status': 'verified', 'complete': True,
                                                  'candidates': []}}
        if i < len(durations):
            item['evidence'] = {'fingerprint': {'duration': durations[i]}}
        result.append(item)
    return result


class ReleaseRankingTests(TestCase):
    def prioritize(self, rows, ids, album='Album', delivered=None):
        with patch.object(lookup, 'get_release_metadata', side_effect=AssertionError('network metadata lookup')), \
             patch.object(lookup, '_musicbrainz_call', side_effect=AssertionError('provider I/O')):
            return lookup.prioritize_release_candidates(
                rows, ids, local_album=album, local_artist='Artist',
                delivered_count=delivered if delivered is not None else len(rows))

    def test_fingerprint_song_coverage_overrules_perfect_size_for_unrelated_release(self):
        matched = release('named', count=11)
        noise = release('noise', title='Various Hits', count=10)
        rows = audits([[matched, noise], [matched], [matched]])
        self.assertEqual(['named', 'noise'], self.prioritize(rows, ['noise', 'named'], delivered=10))

    def test_approximate_size_tiebreaker_never_discards_partial_editions(self):
        rows = audits([[release('too-short', count=8), release('near', count=12),
                       release('deluxe', count=17)]])
        found = self.prioritize(rows, ['too-short', 'deluxe', 'near'], delivered=11)
        self.assertEqual(['near', 'deluxe', 'too-short'], found)
        self.assertEqual(3, len(found))

    def test_audio_ties_prefer_named_album_and_official_status(self):
        rows = audits([[release('bootleg', status='Bootleg'), release('official'),
                       release('comp', title='Compilation')]])
        order = self.prioritize(rows, ['bootleg', 'comp', 'official'])
        self.assertEqual('official', order[0])
        self.assertLess(order.index('official'), order.index('bootleg'))

    def test_digital_after_all_stronger_evidence(self):
        rows = audits([[release('physical', digital=False, count=10),
                       release('digital', digital=True, count=10)]])
        self.assertEqual('digital', self.prioritize(rows, ['physical', 'digital'], delivered=10)[0])

    def test_duration_is_fuzzy_when_full_release_is_known(self):
        rows = audits([[release('far', count=2, durations=[170, 190]),
                       release('close', count=2, durations=[200, 200])],
                      [release('far', count=2, durations=[170, 190]),
                       release('close', count=2, durations=[200, 200])]], durations=[201, 199])
        self.assertEqual('close', self.prioritize(rows, ['far','close'])[0])

    def test_partial_release_uses_only_audio_matched_track_duration(self):
        close = release('close', count=3)
        distant = release('distant', count=3)
        close['medium-list'][0]['track-list'] = [
            {'recording': {'id':'rec-0'}, 'length':'198000'},
            {'recording': {'id':'other'}, 'length':'210000'},
            {'recording': {'id':'more'}, 'length':'150000'}]
        distant['medium-list'][0]['track-list'] = [
            {'recording': {'id':'rec-0'}, 'length':'160000'},
            {'recording': {'id':'other'}, 'length':'210000'},
            {'recording': {'id':'more'}, 'length':'150000'}]
        rows = audits([[distant, close]], durations=[200])
        self.assertEqual('close',self.prioritize(rows,['distant','close'])[0])

    def test_partial_total_duration_cannot_disqualify_long_release(self):
        rows = audits([[release('bigger', count=18, durations=[100]*18),
                       release('smaller', count=2, durations=[200, 200])]], durations=[200])
        self.assertEqual({'bigger','smaller'}, set(self.prioritize(rows, ['bigger','smaller'])))

    def test_explicit_deluxe_edition_does_not_prefer_standard(self):
        rows = audits([[release('standard', title='Album',count=12),
                       release('deluxe', title='Album (Deluxe)',count=12)]])
        self.assertEqual('deluxe', self.prioritize(rows, ['standard','deluxe'], album='Album (Deluxe)')[0])

    def test_named_release_reaches_front_of_hundred_candidate_queue(self):
        decoys = [release(f'noise-{i:03d}', title='Compilation', status='Official', count=100)
                  for i in range(110)]
        named = release('best-edition', title='Album', status='Official', count=12, digital=True)
        rows = audits([[*decoys, named], [named], [named]])
        incoming = [item['id'] for item in decoys] + ['best-edition']
        sorted_ids = self.prioritize(rows, incoming, delivered=11)
        self.assertEqual('best-edition', sorted_ids[0])
        self.assertEqual(len(incoming),len(sorted_ids))
        self.assertEqual(set(incoming),set(sorted_ids))

    def test_known_nonofficial_status_has_no_automatic_approval(self):
        rows = audits([[release('bootleg', status='Bootleg'),
                        release('official', status='Official')]])
        self.assertTrue(lookup.release_is_known_unofficial(rows,'bootleg'))
        self.assertFalse(lookup.release_is_known_unofficial(rows,'official'))
        self.assertFalse(lookup.release_is_known_unofficial(rows,'unknown'))

    def test_unknown_metadata_preserves_original_order(self):
        rows = audits([[{'id':'one'}, {'id':'two'}]])
        self.assertEqual(['two','one'], self.prioritize(rows, ['two','one'], album=''))

    def test_eligible_but_unmatched_official_albums_do_not_become_recording_proof(self):
        rows = audits([[release('known',title='Compilation',status='Official')],
                      [release('known',title='Compilation',status='Official')],
                      []])
        self.assertEqual(['known','claimed'], self.prioritize(rows,['claimed','known']))
