"""Loose tracks with no supplied album or qualifying catalog release."""
from pathlib import Path
import os
import subprocess
from unittest.mock import patch

from mutagen.flac import FLAC, Picture

import lookup
import mixie
import mixie_events
import sort
import tag
from test_recording_tag_corrections import recording
from test_staged_completion import StagedFixture


_search = mixie._nominate_named_album_releases


class UnknownAlbumSingles(StagedFixture):
    def loose(self, title, album=None, *, filename='download.flac', folder='', position=None):
        self.alternatives['no-hit'] = []
        path = self.inbox / folder / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        # Different songs need different audio to exercise grouping before lookup.
        frequency = 440 + 220 * len(self.tokens)
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        f'sine=frequency={frequency}:duration=0.15', str(path)], check=True)
        self.tokens[filename] = 'no-hit'
        track = FLAC(path)
        track.update(title=title, artist='Band', genre='Test')
        if album is not None:
            track['album'] = album
        if position is not None:
            track['tracknumber'] = position
        image = Picture()
        image.type, image.mime, image.data = 3, self.cover['mime'], self.cover['data']
        track.add_picture(image)
        track.save()
        return path

    def test_missing_album_and_position_reach_library_and_backup(self):
        self.loose('Night Drive')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        output, = self.library.rglob('*.flac')
        self.assertEqual(self.library / 'Band/Night Drive (Single)', output.parent)
        row = tag.read_track_metadata(output)
        self.assertEqual(('Night Drive (Single)',), row['album'])
        self.assertEqual(('Night Drive',), row['title'])
        self.assertEqual({1}, tag.get_track_totals(row))
        self.assertTrue((self.backup / 'Library/Band/Night Drive (Single).zip').is_file())
        before = sort.file_manifest(self.library)
        self.ingest()
        self.assertEqual(before, sort.file_manifest(self.library))

    def test_placeholder_inside_download_folder_is_not_an_album(self):
        source = self.loose('Signal (Live)', '  uNkNoWn  ALBUM ', folder='New downloads', position='1/1')
        original = source.read_bytes()
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        plan = mixie.preview_album(album, 'DISPOSABLE-OFFLINE-TEST-KEY', auto_mode=True)
        self.assertFalse(plan['partial'])
        self.assertFalse(plan['identities'])
        self.assertNotIn('single_release_id', plan['source_confidence'])
        receipt = mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        output = Path(next(iter(receipt.input_map.values()))['destination'])
        self.assertEqual(('Signal (Live) (Single)',), tag.read_track_metadata(output)['album'])
        self.assertEqual(original, source.read_bytes())

    def test_recording_with_no_release_uses_the_final_title(self):
        self.loose('quiet night', 'Unknown Album')
        self.recordings['recording'] = recording('recording', 'Quiet Night', 'Band',
                                                  **{'release-count': 0, 'release-list': []})
        self.alternatives['no-hit'] = ['recording']
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        output, = self.library.rglob('*.flac')
        row = tag.read_track_metadata(output)
        self.assertEqual(('Quiet Night',), row['title'])
        self.assertEqual(('Quiet Night (Single)',), row['album'])

    def test_existing_album_recording_wins_without_a_second_library_copy(self):
        self.release('full', 'Full Record', 'Band', ['Signal', 'Other'])
        self.song('Full', 'a.flac', 'Full Record', 'Band', 'Signal', 'full-1', '1/2')
        self.song('Full', 'b.flac', 'Full Record', 'Band', 'Other', 'full-2', '2/2')
        self.ingest()
        self.assertEqual(2, len(list(self.library.rglob('*.flac'))), self.log.getvalue())
        before = sort.file_manifest(self.library)
        self.song('Drop', 'extra.flac', 'Unknown Album', 'Band', 'Signal', 'full-1')
        with patch.object(mixie, 'preview_album', side_effect=AssertionError('duplicate reached provider')):
            self.ingest()
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        self.assertFalse(list(self.stage.rglob('*.flac')))

    def test_independent_loose_tracks_keep_their_titles_and_one_suffix(self):
        self.loose('North (Single)', 'Unknown', filename='first.flac')
        self.loose('South', '   ', filename='second.flac')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        self.assertEqual({'North (Single)': 'North (Single)', 'South': 'South (Single)'},
                         {FLAC(p)['title'][0]: FLAC(p)['album'][0] for p in self.library.rglob('*.flac')})

    def test_multitrack_numbering_is_not_a_standalone_song(self):
        self.loose('Overture', 'Unknown Album', position='1/8')
        self.ingest()
        self.assertTrue(mixie.load_review_queue(), self.log.getvalue())
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_named_parent_is_preserved(self):
        self.loose('Opening', 'An Actual Album', position='1/8')
        self.ingest()
        output, = self.library.rglob('*.flac')
        self.assertEqual(('An Actual Album',), tag.read_track_metadata(output)['album'])

    def test_unknown_album_on_mp3_uses_the_title_instead_of_the_filename(self):
        self.alternatives['no-hit'] = []
        self.song('Download', 'track01.mp3', 'Unknown Album', 'Band', 'Orbit', 'no-hit')
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        output, = self.library.rglob('*.mp3')
        self.assertEqual(('Orbit (Single)',), tag.read_track_metadata(output)['album'])

    def test_missing_title_or_contrary_release_tags_stay_in_review(self):
        for i, (key, value) in enumerate((('title', ''), ('discnumber', '1/2'),
                                         ('tracktotal', '9'), ('musicbrainz_albumid', 'release-id'))):
            source = self.loose(f'Song {i}', 'Unknown Album', filename=f'file-{i}.flac')
            track = FLAC(source)
            track[key] = value
            track.save()
        self.ingest()
        self.assertEqual(4, len(mixie.load_review_queue()), self.log.getvalue())
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_failed_single_search_does_not_authorize_a_local_filing(self):
        self.loose('Opening', 'Unknown Album')
        with patch.object(mixie, '_nominate_named_album_releases', _search), \
                patch.object(lookup, 'find_exact_album_releases', side_effect=TimeoutError) as search:
            self.ingest()
        self.assertEqual(2, search.call_count, self.log.getvalue())
        issue, = mixie.load_review_queue()
        self.assertEqual('provider_unavailable', issue['details']['kind'])
        self.assertFalse(list(self.library.rglob('*.flac')))
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        self.assertTrue((self.library / 'Band/Opening (Single)').is_dir())

    def test_workstation_displays_the_single_only_after_verification(self):
        try:
            from PySide6.QtWidgets import QApplication
            from gui.window import Window
        except ImportError:
            self.skipTest('Native Qt dependencies are unavailable.')
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        app = QApplication.instance() or QApplication([])
        window = Window()
        self.addCleanup(window.close)
        self.loose('Opening', 'Unknown Album')
        events = []
        with mixie_events.observe(events.append):
            self.ingest()
        observed = {}
        for event in events:
            window.ingest.ingest_event(event)
            if event['type'] == 'tag_changes':
                node, = window.ingest.albums.values()
                observed[event['status']] = node.text(0)
        self.assertEqual('Unknown Album', observed['proposed'])
        self.assertEqual('Opening (Single)', observed['library_verified'])

    def test_two_untagged_songs_supplied_as_one_album_stay_together(self):
        self.loose('Opening', folder='Collection', filename='first.flac')
        self.loose('Closing', folder='Collection', filename='last.flac')
        self.ingest()
        self.assertTrue(mixie.load_review_queue(), self.log.getvalue())
        self.assertFalse(list(self.library.rglob('*.flac')))
