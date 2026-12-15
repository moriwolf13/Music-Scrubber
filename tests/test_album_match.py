"""Check album-wide assignments without network access or a tagged track order."""
from copy import deepcopy
from unittest.mock import patch

import lookup
from ingest import album_match
from support import WorkspaceCase
from test_recording_tag_corrections import recording, snapshot


class AlbumMatchTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        name = 'Highlights Volume Two: Greatest Hits'
        printed = 'Greatest Hits: Highlights Vol. 2'
        self.album = dict(album=name, tracks=[])
        self.hits = {}
        self.tracks = lookup.ReleaseTracklist()
        self.tracks.complete = True
        self.meta = dict(release_id='a', album_artist='Band', album=printed,
                         status='Official', release_type='Album')
        self.releases = [{'id': 'a', 'title': printed}]
        for i, title in enumerate(('Begin', 'Middle', 'End'), 1):
            path = (self.script / f'{i}.flac').resolve()
            self.album['tracks'].append(dict(path=path, artist=('Band',), title=(title,), album=(name,)))
            self.hits[path] = [
                recording(str(i), title, 'Band', **{'release-list': self.releases}),
                recording('wrong', 'Other Song', 'Other Band',
                          **{'release-list': [dict(id='other', title='Elsewhere')]}),
            ]
            self.tracks.append(dict(disc='1', number=str(i), title=title, recording_id=str(i),
                                    length='150', **{'artist-credit-phrase': 'Band'}))
        self.first, self.second, _ = self.hits
        self.album['tracks'].reverse()
        self.catalog = {'a': self.meta}
        self.listings = {'a': self.tracks}
        self.stack.enter_context(patch.object(lookup, 'get_release_metadata', side_effect=self.catalog.__getitem__))
        self.lookup = self.stack.enter_context(patch.object(lookup, 'get_release_tracklist',
                                                           side_effect=self.listings.__getitem__))

    def resolve(self):
        audits = {p: snapshot(records) for p, records in self.hits.items()}
        return album_match.resolve(self.album, audits)

    def test_jumbled_files_and_unrelated_ties(self):
        mapped, releases = self.resolve()
        self.assertEqual(['a'], releases)
        self.assertEqual((1, 1), mapped[self.first]['slot'])
        self.assertEqual('Band', mapped[self.first]['artist'])
        self.lookup.assert_called_once_with('a')

    def test_generic_length_conflict_needs_release_timing_and_other_tracks(self):
        self.hits[self.first][0]['length'] = 6180
        # Two eligible recordings force a review instead of an independent
        # anchor on the unrelated song.
        self.hits[self.first].append(recording('other', 'Another', 'Other Band'))
        self.tracks[0]['length'] = 1000
        self.assertEqual(3, len(self.resolve()[0]))
        self.tracks[0]['length'] = 1151
        self.assertEqual(({}, []), self.resolve())
        self.tracks[0]['length'] = 150
        self.hits[self.second][0]['length'] = 5400
        self.hits[self.second].append(recording('also', 'Another', 'Other Band'))
        self.assertEqual(({}, []), self.resolve())

    def test_live_remaster_and_edit_ties_stay_unresolved(self):
        for version in ('Live', '2013 Remaster', 'Instrumental', 'Radio Edit', 'Clean'):
            with self.subTest(version=version):
                self.hits[self.first][1] = recording('alt', f'Begin ({version})', 'Band')
                self.assertEqual(({}, []), self.resolve())

    def test_ambiguous_assignments_cannot_use_local_titles_to_break_a_tie(self):
        self.hits[self.first].append(self.hits[self.second][0])
        self.hits[self.second].append(self.hits[self.first][0])
        self.assertEqual(({}, []), self.resolve())

    def test_other_performer_or_incomplete_edition_never_authorizes_a_change(self):
        self.meta['album_artist'] = 'Other Band'
        self.assertEqual(({}, []), self.resolve())
        self.meta['album_artist'] = 'Band'
        self.tracks.complete = False
        self.assertEqual(({}, []), self.resolve())
        self.tracks.complete = True
        self.tracks[0]['artist-credit-phrase'] = 'Other Band'
        self.assertEqual(({}, []), self.resolve())

    def test_equivalent_countries_can_agree_but_distinct_editions_cannot(self):
        self.releases.append(dict(id='b', title=self.meta['album']))
        self.catalog['b'] = dict(self.meta, release_id='b', country='US')
        self.listings['b'] = deepcopy(self.tracks)
        self.assertEqual({'a', 'b'}, set(self.resolve()[1]))
        self.catalog['b']['disambiguation'] = '2011 Remaster'
        self.assertEqual(({}, []), self.resolve())
        del self.catalog['b']['disambiguation']
        self.listings['b'][2].update(disc='2', number='1')
        self.assertEqual(({}, []), self.resolve())

    def test_distinct_volume_numbers_stay_separate(self):
        self.releases[0]['title'] = 'Highlights Vol. 1: Greatest Hits'
        self.assertEqual(({}, []), self.resolve())
        self.lookup.assert_not_called()
