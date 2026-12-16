"""Exercise album-wide decisions with a synthetic catalog and no provider traffic."""
from unittest.mock import patch

import audio
import lookup
import mixie_source_librarian as librarian
from ingest import source_sequence as sequence
from support import WorkspaceCase, make_cover
from test_recording_tag_corrections import recording, snapshot


class AlbumContext(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.tracks = lookup.ReleaseTracklist()
        self.tracks.complete = True
        self.meta = dict(release_id='r', album='Dawn', album_artist='Band', status='Official')
        self.stack.enter_context(patch.object(lookup, 'get_release_metadata', return_value=self.meta))
        self.stack.enter_context(patch.object(lookup, 'get_release_tracklist', return_value=self.tracks))
        self.build()

    def build(self, count=12, album='Dawn'):
        self.tracks.clear()
        self.album = dict(album=album, tracks=[])
        self.audits = {}
        for n in range(1, count+1):
            title = f'Song {n}'
            path = self.stage / (title + '.flac')
            row = dict(path=path, title=(title,), artist=('Band',), album_artist=('Band',),
                       album=(album,), track_number=(str(n),), track_total=(), disc_number=(),
                       disc_total=(), date=('2020',), genre=('Rock',))
            self.album['tracks'].append(row)
            self.tracks.append(dict(recording_id=str(n), title=title, length=(200+n)*1000,
                                    disc=1, number=n, **{'artist-credit-phrase': 'Band'}))
            self.hear(n, [self.hit(n)])

    def hit(self, number, identifier=None, title=None, artist='Band', offset=0, note=''):
        return recording(identifier or str(number), title or f'Song {number}', artist,
                         length=(200+number)*1000+offset, disambiguation=note)

    def hear(self, number, records, scores=None):
        row = self.album['tracks'][number-1]
        audit = snapshot(records, scores)
        ev = audit['evidence']
        ev['fingerprint']['duration'] = 200 + number
        result = audio.assess_recording_candidates(ev['fingerprint'], ev['candidates'], ev['recordings'])
        audit.update(path=row['path'], existing=row, details=result['details'], assessment=result,
                     status='preliminary_match' if result['status'] == 'verified' else 'needs_review')
        self.audits[row['path']] = audit

    def resolve(self):
        return sequence.corroborate(self.album, self.audits, ['r'])[0]

    def test_one_off_list_mix_needs_every_other_position_and_no_marked_variant(self):
        self.build(7)
        for version in ('rough mix', 'instrumental'):
            self.hear(3, [self.hit(3, offset=500), self.hit(3, 'alt', note=version)])
            self.assertEqual(len(self.resolve()), 7)
        for version in ('live', 'demo', 'acoustic', 'radio edit'):
            self.hear(3, [self.hit(3), self.hit(3, 'alt', note=version)])
            self.assertFalse(self.resolve())
        self.hear(3, [self.hit(3), self.hit(3, 'alt', note='instrumental')])
        self.hear(4, [self.hit(4), self.hit(4, 'alt-2', note='rough mix')])
        self.assertFalse(self.resolve())

    def test_two_weak_nominations_one_duration_outlier_and_no_recording_assignments(self):
        self.hear(1, [], {'1': .94})
        self.hear(3, [], {'3': .935})
        self.hear(6, [self.hit(6, offset=8000)])
        self.tracks[5]['length'] += 8100
        plan = librarian.propose_source_album(
            self.album, list(self.audits.values()), {'provenance': {'import_name':'album'}},
            'test', self.stage, allow_preliminary=True, edition_ids=['r'], selected_cover=make_cover())
        self.assertEqual(plan['source_confidence']['timing_only'], 2)
        self.assertEqual(plan['identities'], {})
        self.assertEqual(plan['compatible_ids'], [])
        self.assertFalse(any(p['field'] in ('title', 'artist') for p in plan['proposals']))
        with patch.dict(self.tracks[5], length=240000):
            self.assertFalse(self.resolve())
        self.hear(2, [], {'2': .94})
        self.assertFalse(self.resolve())

    def test_compilation_preserves_an_independently_identified_edit(self):
        local = 'Song 3 (Club edit)'
        listed = 'Song 3 (Club version)'
        self.album['tracks'][2]['title'] = (local,)
        self.tracks[2].update(title=listed, length=223000)
        self.hear(3, [self.hit(3, title=listed, offset=20000), self.hit(3, 'owned', local)])
        self.hear(4, [self.hit(4, offset=5400), self.hit(4, 'other', offset=1500),
                      self.hit(4, 'stray', 'Other song')])
        self.tracks[3]['length'] += 5400
        matches = self.resolve()
        self.assertEqual(matches[self.stage/'Song 3.flac']['title'], local)
        with patch.dict(self.tracks[2], title='Song 3 (Concert version)'):
            self.assertFalse(self.resolve())
        self.hear(3, [self.hit(3, title=listed, offset=20000), self.hit(3, 'owned', local, artist='Other')])
        self.assertFalse(self.resolve())

    def test_precise_sequence_can_resolve_a_bad_generic_length_but_cannot_steal_another_slot(self):
        self.hear(2, [self.hit(2, offset=5200), self.hit(2, 'off-list', 'Unrelated', offset=1200)])
        self.hear(3, [self.hit(3), self.hit(3, 'also')])
        self.assertEqual(len(self.resolve()), 12)
        with patch.dict(self.tracks[4], length=206000):
            self.assertFalse(self.resolve())
        self.hear(2, [self.hit(2, offset=5200), self.hit(2, '6', 'Song 6', offset=1200)])
        self.assertFalse(self.resolve())

    def test_exact_compilation_timing_and_split_credit_require_a_real_performer(self):
        self.tracks[1]['artist-credit-phrase'] = 'DJs & Band'
        self.hear(2, [self.hit(2, artist='D.J.s'), self.hit(2, 'alt', artist='Stranger')])
        self.album['tracks'][2]['title'] = ('Song 3 (From “A Film” Soundtrack)',)
        self.hear(3, [self.hit(3), self.hit(3, 'also')])
        self.assertEqual(len(self.resolve()), 12)
        self.tracks[1]['artist-credit-phrase'] = 'DJs & Another'
        self.assertFalse(self.resolve())

    def test_diacritics_and_live_location_cannot_hide_a_conflicting_venue(self):
        self.meta['album_artist'] = 'Bänd'
        live = 'Song 1 (Live in Albany, NY)'
        row = self.album['tracks'][0]
        del self.audits[row['path']]
        row.update(title=(live,), path=self.stage/(live+'.flac'))
        self.tracks[0].update(title=live, recording_disambiguation='live, 2008, Albany, NY')
        self.hear(1, [self.hit(1, note='live, 2008, Albany, NY')])
        self.hear(3, [self.hit(3), self.hit(3, 'also')])
        self.assertEqual(len(self.resolve()), 12)
        reports = [dict(tracklist=self.tracks, release_id='r')]
        def conflict():
            return librarian.named_sequence_conflict(self.album, list(self.audits.values()), reports)
        self.assertIsNone(conflict())
        self.hear(1, [self.hit(1, note='live, 2008, Boston, MA')])
        self.assertIn('Albany', conflict())

    def test_single_soundtrack_suffix_requires_the_right_official_single_and_artist(self):
        self.build(1, album='Song 1 (Single)')
        self.meta.update(album='Song 1 (From “A Film”)', release_type='Single')
        self.hear(1, [self.hit(1), self.hit(1, 'other', artist='Tribute Band')])
        self.assertEqual(len(self.resolve()), 1)
        for change in (dict(release_type='Album'), dict(album_artist='Tribute Band'),
                       dict(album='Song 1 (Live)'), dict(status='Bootleg')):
            with patch.dict(self.meta, change):
                self.assertFalse(self.resolve())
