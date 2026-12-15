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

    def add_edition(self, rid, **metadata):
        self.releases.append(dict(id=rid, title=self.meta['album'], status='Official', **metadata))
        self.catalog[rid] = dict(self.meta, release_id=rid, **metadata)
        self.listings[rid] = deepcopy(self.tracks)

    def numbered_catalog(self):
        self.releases[0].update(status='Official', country='DE')
        for row in self.album['tracks']:
            row['track_number'] = (f"{row['path'].stem}/3",)
        for i in range(1, 30):
            self.add_edition(str(i), country='US' if i == 28 else 'XW' if i == 25 else 'GB')

    def test_thirty_regional_editions_need_one_complete_representative(self):
        self.numbered_catalog()
        mapped, releases = self.resolve()
        self.assertEqual(3, len(mapped))
        self.assertEqual(['28'], releases)
        self.lookup.assert_called_once_with('28')
        self.listings['28'].complete = False
        self.assertEqual(['25'], self.resolve()[1])
        self.assertEqual(3, self.lookup.call_count)

    def test_same_catalog_with_independent_hits_and_no_ties(self):
        self.numbered_catalog()
        for hits in self.hits.values():
            del hits[1:]
        self.assertEqual(['28'], self.resolve()[1])
        self.lookup.assert_called_once_with('28')

    def test_no_skipping_when_order_is_missing_or_an_edition_has_different_discs(self):
        self.numbered_catalog()
        self.album['tracks'][0].pop('track_number')
        self.assertEqual(30, len(self.resolve()[1]))
        self.album['tracks'][0]['track_number'] = ('3',)
        self.releases[-1]['medium-count'] = '2'
        self.listings['29'][2].update(disc='2', number='1')
        self.assertEqual(({}, []), self.resolve())

    def test_one_distinct_master_in_a_large_catalog_still_matters(self):
        self.numbered_catalog()
        self.releases[-1]['disambiguation'] = '2010 remaster'
        self.catalog['29']['disambiguation'] = '2010 remaster'
        self.assertEqual(({}, []), self.resolve())

    def test_unreported_version_on_the_first_pressing_requires_a_second_check(self):
        self.numbered_catalog()
        self.catalog['28']['disambiguation'] = '2010 remaster'
        self.assertEqual(({}, []), self.resolve())
        self.assertEqual(2, self.lookup.call_count)

    def test_an_explicit_recording_can_explain_an_omitted_rating(self):
        self.add_edition('b', disambiguation='explicit')
        self.assertEqual(({}, []), self.resolve())
        self.hits[self.first][0]['disambiguation'] = 'explicit album version'
        self.assertEqual({'a', 'b'}, set(self.resolve()[1]))
        self.add_edition('c', disambiguation='clean')
        self.assertEqual(({}, []), self.resolve())

    def test_omitted_guest_must_be_on_the_exact_recording(self):
        self.add_edition('b')
        self.listings['b'][1]['artist-credit-phrase'] = 'Band feat. Guest'
        self.assertEqual(({}, []), self.resolve())
        self.hits[self.second][0]['artist-credit-phrase'] = 'Band feat. Guest'
        mapped, releases = self.resolve()
        self.assertEqual({'a', 'b'}, set(releases))
        self.assertEqual('Band', mapped[self.second]['artist'])
        self.listings['b'][1]['artist-credit-phrase'] = 'Band ft. Guest'
        self.assertEqual({'a', 'b'}, set(self.resolve()[1]))
        self.listings['b'][1]['artist-credit-phrase'] = 'Band feat. Another'
        # The second release now contradicts the recording. Only the first fits.
        self.assertEqual(['a'], self.resolve()[1])
        self.album['tracks'][1]['artist'] = ('Band feat. Another',)
        self.assertEqual(({}, []), self.resolve())

    def test_a_third_release_cannot_bridge_missing_guest_and_changed_recording(self):
        self.hits[self.second][0]['artist-credit-phrase'] = 'Band feat. Guest'
        self.add_edition('b')
        self.add_edition('c')
        self.listings['b'][1]['artist-credit-phrase'] = 'Band feat. Guest'
        other = dict(self.hits[self.first][0], id='alternate', **{'release-list': [self.releases[-1]]})
        self.hits[self.first].append(other)
        self.listings['c'][0]['recording_id'] = other['id']
        self.assertEqual(({}, []), self.resolve())
        self.releases.reverse()
        self.assertEqual(({}, []), self.resolve())

    def test_typography_and_one_typo_require_an_audio_assignment(self):
        self.meta['album'] = self.releases[0]['title'] = 'Greatest Hits — Highligths Vol. 2'
        self.hits[self.first][0]['title'] = self.tracks[0]['title'] = 'Don’t Stop'
        self.album['tracks'][-1]['title'] = ('Dont Stop',)
        self.hits[self.second][0]['title'] = self.tracks[1]['title'] = 'Something'
        self.album['tracks'][1]['title'] = ('Somethign',)
        mapped, _ = self.resolve()
        self.assertEqual('Dont Stop', mapped[self.first]['title'])
        self.assertEqual('Something', mapped[self.second]['title'])
        self.tracks[1]['title'] = 'Somethong'
        self.assertEqual(({}, []), self.resolve())
        self.tracks[1]['title'] = 'Something'
        self.tracks[1]['recording_id'] = 'unknown'
        self.assertEqual(({}, []), self.resolve())

    def test_catalog_misspelling_never_overwrites_a_supported_title(self):
        self.hits[self.first][0]['title'] = 'Beginning'
        self.album['tracks'][-1]['title'] = ('Beginning',)
        self.tracks[0]['title'] = 'Beginnign'
        self.assertEqual('Beginning', self.resolve()[0][self.first]['title'])
        self.tracks[0]['title'] = 'Beginning (Edit)'
        self.assertEqual(({}, []), self.resolve())

    def test_a_number_or_a_version_is_never_a_typo(self):
        from ingest.edition_match import album_key, same_album
        for a, b in [('Vol. 2', 'Volume Three'), ('Part I', 'Part II'), ('Volume 1', 'Volume 10'),
                     ('Acoustic', 'Acoustix'), ('Original', 'Originsl'), ('Deluxe', 'Deluxe Edition'),
                     ('Song 1', 'Song 2'), ('Live', 'Life'), ('1989', '1988'), ('', '')]:
            with self.subTest(title=a):
                self.assertFalse(same_album(album_key(a), album_key(b)))

    def review_issue(self):
        from reviewing import edition
        self.numbered_catalog()
        rows = [dict(release_id=rid, title=meta['album'], country=meta.get('country'),
                     tracklist_complete=True, tracklist=self.listings[rid]) for rid, meta in self.catalog.items()]
        issue = dict(album=self.album['album'], details=dict(releases=rows, tracks=[
            dict(evidence=dict(recordings={r['id']: r for r in hits})) for hits in self.hits.values()]))
        return edition, issue

    def test_review_collapses_thirty_choices_and_preserves_the_exact_choice(self):
        edition, issue = self.review_issue()
        compact, full = edition.options(issue)
        self.assertEqual(30, len(full))
        self.assertEqual(['28'], [r['release_id'] for r in compact])
        self.assertIn('30 editions', edition.label(compact[0]))
        issue['chosen_edition'] = '9'
        self.assertEqual('9', edition.options(issue)[0][0]['release_id'])
        self.assertEqual(30, len(edition.candidates(issue)))
        self.assertNotIn('edition_count', issue['details']['releases'][0])

    def test_review_protects_layout_edits_incomplete_lists_and_source_assignments(self):
        edition, issue = self.review_issue()
        rows = issue['details']['releases']
        rows[0]['tracklist_complete'] = False
        rows[1]['matched'] = {'[1,1]': 'different.flac'}
        rows[2]['disambiguation'] = 'Clean'
        rows[3]['disambiguation'] = 'Explicit'
        rows[4]['tracklist'][2].update(disc='2', number='1')
        rows[5]['tracklist'][0]['recording_id'] = 'alternate'
        rows[6]['tracklist'][0]['title'] += ' (Live)'
        rows[7]['tracklist'][0]['length'] = 1330
        rows[8]['tracklist'][0]['artist-credit-phrase'] = 'Other Band'
        rows[9]['tracklist'].pop()
        compact, _ = edition.options(issue)
        self.assertEqual(11, len(compact))
        self.assertEqual(20, max(r['edition_count'] for r in compact))

    def test_review_dialog_can_expand_and_use_an_exact_id(self):
        import os
        try:
            from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QPushButton, QWidget
            from gui.review import Review
        except ImportError:
            self.skipTest('Native Qt dependencies are unavailable.')
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        app = QApplication.instance() or QApplication([])
        panel = QWidget()
        panel.model = dict(editions=[('2 editions', 'us')], chosen=None,
                           all_editions=[('US', 'us'), ('Worldwide', 'xw')])
        actions = []
        panel.action = lambda action, value: actions.append((action, value))

        def drive(dialog):
            choices = dialog.findChild(QComboBox)
            self.assertEqual(2, choices.count())
            choices.setCurrentIndex(1)
            dialog.findChild(QCheckBox).click()
            self.assertEqual(3, choices.count())
            self.assertEqual('us', choices.currentData())
            choices.setCurrentIndex(2)
            next(b for b in dialog.findChildren(QPushButton) if b.text() == 'Use release tags').click()

        with patch.object(QDialog, 'exec', drive):
            Review.release_dialog(panel)
        self.assertEqual([('release', 'xw')], actions)
        panel.deleteLater()
        app.processEvents()

    def test_shortlist_hides_unrelated_one_song_appearances_only_with_a_named_album(self):
        edition, issue = self.review_issue()
        rows = issue['details']['releases']
        for i in range(12):
            rows.append(dict(release_id=f'other-{i}', title=f'A Different Album {i}',
                             tracklist_complete=True, tracklist=[self.tracks[0]]))
        compact, full = edition.options(issue)
        self.assertEqual(42, len(full))
        self.assertEqual(['28'], [row['release_id'] for row in compact])
        issue['chosen_edition'] = 'other-4'
        self.assertEqual(['28', 'other-4'], [row['release_id'] for row in edition.options(issue)[0]])
        issue['album'] = 'Unidentified'
        self.assertEqual(13, len(edition.options(issue)[0]))

    def test_fuzzy_discovery_keeps_different_album_with_strong_support(self):
        audits = []
        for i in range(4):
            releases = [dict(id='named', title=self.meta['album']), dict(id='alternative', title='Another')]
            if i == 0:
                releases.append(dict(id='unrelated', title='Compilation'))
            audits.append(dict(path=str(i), details={'release-list': releases}))
        kept, _, dropped = lookup.delivery_candidates(
            audits, ['named', 'alternative', 'unrelated'], self.album['album'], scoped=True)
        self.assertEqual(['named', 'alternative'], kept)
        self.assertEqual({'unrelated'}, dropped)
