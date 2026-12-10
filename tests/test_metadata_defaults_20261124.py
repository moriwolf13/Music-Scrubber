"""User-defined metadata defaults; use disposable isolated fixture workspaces."""
from pathlib import Path
from unittest.mock import patch
from shutil import copy2

import mixie
import tag
from support import WorkspaceCase, make_audio, metadata_record


class MetadataDefaults20261124(WorkspaceCase):
    def test_partial_release_total_can_be_corrected_without_authorizing_positions(self):
        path = make_audio(self.stage / 'Partial' / 'Authority.flac',
                          title='Authority', album='For One Night Only',
                          artist='Hemlock', tracknumber='1/23', tracktotal='23')
        metadata = tag.read_track_metadata(path)
        release = [{'disc': '1', 'number': str(n)} for n in range(1, 35)]
        matched = {('1', '1'): path}
        with patch.object(tag, 'read_track_metadata', return_value=metadata):
            with self.assertRaises(tag.MetadataConflictError):
                tag.propose_release_numbering(matched, release, allow_partial=True)
            plan = tag.propose_release_numbering(matched, release, allow_partial=True,
                                                 independently_verified_totals=True)
        self.assertEqual(1, len(plan))
        self.assertEqual(('track_total', 34), (plan[0]['field'], plan[0]['value']))
        self.assertTrue(plan[0]['verified_release_position'])
        self.assertEqual(['23'], plan[0]['previous'])
        self.assertEqual({23}, tag.get_track_totals(tag.read_track_metadata(path)))

    def test_verified_total_is_written_to_copy_and_original_kept_intact(self):
        source = make_audio(self.stage / 'Partial' / 'Source.mp3',
                            title='Song', album='Album', artist='Artist',
                            tracknumber='1/23')
        release = [{'disc': '1', 'number': str(n)} for n in range(1, 35)]
        proposals = tag.propose_release_numbering({('1', '1'): source}, release,
                      allow_partial=True, independently_verified_totals=True)
        working = self.root / '.mixie-work-total-proposal'
        working.mkdir()
        target = working / source.name
        copy2(source, target)
        self.assertEqual(1, tag.apply_corrections(
            [{**item, 'path': target} for item in proposals], approved=True))
        self.assertEqual({34}, tag.get_track_totals(tag.read_track_metadata(target)))
        self.assertEqual({23}, tag.get_track_totals(tag.read_track_metadata(source)))

    def test_unverified_totals_never_grant_track_position_overrides(self):
        path = make_audio(self.stage / 'Partial' / 'WrongNumber.flac',
                          title='Authority', album='For One Night Only',
                          artist='Hemlock', tracknumber='6/23', tracktotal='23')
        release = [{'disc': '1', 'number': str(n)} for n in range(1, 35)]
        with self.assertRaises(tag.MetadataConflictError) as error:
            tag.propose_release_numbering({('1', '1'): path}, release, allow_partial=True,
                                          independently_verified_totals=True)
        self.assertEqual('track_number', error.exception.field)

    def test_unknown_genre_written_only_to_isolated_copies(self):
        for suffix in ('mp3', 'flac'):
            with self.subTest(format=suffix):
                original = make_audio(self.stage / f'Album/{suffix}/source.{suffix}',
                                      title='Song', album='Album', artist='Artist', genre='Unknown')
                working = self.root / ('.mixie-work-genre-' + suffix)
                working.mkdir()
                target = working / original.name
                copy2(original, target)
                self.assertEqual(1, tag.remove_uncertain_genre_on_copy(target, working))
                self.assertEqual(1, tag.set_unknown_genre_on_copy(target, working))
                self.assertEqual(0, tag.set_unknown_genre_on_copy(target, working))
                self.assertEqual(('Unknown',), tag.read_track_metadata(target)['genre'])
                self.assertEqual(('Unknown',), tag.read_track_metadata(original)['genre'])
                with self.assertRaises(PermissionError):
                    tag.set_unknown_genre_on_copy(original, working)

    def test_real_genre_is_never_overwritten_by_unknown(self):
        original = make_audio(self.stage / 'Album/real.flac', title='Song', genre='Electro Swing')
        working = self.root / '.mixie-work-real-genre'
        working.mkdir()
        target = working / original.name
        copy2(original, target)
        self.assertEqual(0, tag.set_unknown_genre_on_copy(target, working))
        self.assertEqual(('Electro Swing',), tag.read_track_metadata(target)['genre'])

    def test_compilation_album_artist_uses_various_artists_without_audio_authority(self):
        songs = [dict(artist=(name,), album_artist=(), genre=(), path=f'/tmp/{i}.flac')
                 for i, name in enumerate(('Artist A', 'Artist B', 'Artist C'), 1)]
        self.assertIsNone(mixie._suggest_album_artist(songs))
        self.assertEqual('Various Artists', mixie._suggest_compilation_album_artist(songs))
        fields = mixie._auto_album_metadata({'tracks': songs}, {}, {'tracklist': []},
                                            artist_hint=mixie._suggest_compilation_album_artist(songs))
        self.assertEqual('Various Artists', fields['album_artist'])
        self.assertNotIn('genre', fields)

    def test_dominant_artist_and_artist_catalog_genre_are_fallbacks_only(self):
        songs = [dict(artist=('Caravan Palace',), album_artist=(), genre=(), album=('<I°_°I>',),
                      path=f'/tmp/{i}.flac') for i in range(5)]
        songs[4]['artist'] = ('Caravan Palace feat. JFTH',)
        self.assertEqual('Caravan Palace', mixie._suggest_album_artist(songs))
        fields = mixie._auto_album_metadata({'tracks': songs}, {}, {'tracklist': []},
                                            artist_hint='Caravan Palace', genre_hint='Electro Swing')
        self.assertEqual('Electro Swing', fields['genre'])
        self.assertEqual('Caravan Palace', fields['album_artist'])
