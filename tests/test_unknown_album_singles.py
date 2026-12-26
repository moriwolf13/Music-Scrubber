"""Loose tracks with no supplied album or qualifying catalog release."""
from pathlib import Path
import os
import subprocess
import sys
from unittest.mock import patch
from urllib.error import HTTPError

from mutagen.flac import FLAC, Picture

import lookup
import mixie
import mixie_events
import mixie_finalizer as final
import mixie_staging as staging
from ingest import loose_cleanup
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

    def test_singles_share_the_selected_artist_folder_without_rewriting_performers(self):
        from ingest import artist_folders
        artist_folders.group_settings(self.library, ['Lead'], apply=True)
        credits = ['lead x A', 'B, Lead, C', 'D feat. lead', 'Lead and E', 'F & Lead']
        for i, credit in enumerate(credits):
            path = self.loose(f'Song {i}', filename=f'track-{i}.flac')
            track = FLAC(path)
            track['artist'] = credit
            track.save()
        self.ingest()
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue()[-1600:])
        self.assertEqual(['Lead'], [p.name for p in self.library.iterdir()])
        for i, credit in enumerate(credits):
            album = f'Song {i} (Single)'
            path, = (self.library/'Lead'/album).glob('*.flac')
            self.assertEqual([credit], FLAC(path)['artist'])
            self.assertEqual([album], FLAC(path)['album'])
            self.assertTrue((self.backup/'Library/Lead'/(album+'.zip')).is_file())
        self.assertFalse(list(self.inbox.iterdir()))
        self.assertFalse(list(self.stage.rglob('*.flac')))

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

    def mixed_batch(self):
        self.loose('Ready', filename='a.flac')
        self.loose('Waiting', filename='b.flac')
        search = mixie._nominate_named_album_releases
        calls = []

        def lookup_album(title, artist, audits):
            calls.append(title)
            if title == 'Waiting' or calls.count(title) > 1:
                raise HTTPError('offline', 503, 'Unavailable', {}, None)
            return search(title, artist, audits)

        with patch.object(mixie, '_nominate_named_album_releases', side_effect=lookup_album):
            self.ingest()
        self.assertCountEqual(['Ready', 'Waiting', 'Waiting'], calls, self.log.getvalue())

    def retained_batch(self):
        # Recreate a previous release's verified but unpurged shared view.
        with patch.object(loose_cleanup, 'select', return_value=None):
            self.mixed_batch()
        self.assertEqual(2, len(list(self.inbox.iterdir())))
        self.assertEqual(2, len(list((self.stage/'Unsorted').rglob('*.flac'))))
        row, = final._state()['finalized'].values()
        return row

    def check_waiting(self):
        self.assertEqual(['b.flac'], [p.name for p in self.inbox.iterdir()], self.log.getvalue())
        self.assertEqual(['b.flac'], [p.name for p in (self.stage/'Unsorted').rglob('*.flac')])
        issue, = mixie.load_review_queue()
        self.assertEqual('provider_unavailable', issue['details']['kind'])
        self.assertEqual(['Unsorted/b.flac'], issue['tracks'])
        self.assertEqual(mixie.review_fingerprint(issue), issue['source_fingerprint'])
        self.assertEqual(issue['source_fingerprint'], issue['details']['source_fingerprint'])
        self.assertEqual(1, len(list(self.library.rglob('*.flac'))))
        self.assertTrue((self.backup/'Library/Band/Ready (Single).zip').is_file())
        self.assertIsNone(final._state()['active'])

    def test_verified_loose_track_clears_while_provider_waits_then_only_retries_sibling(self):
        events = []
        with mixie_events.observe(events.append):
            self.mixed_batch()
        self.check_waiting()
        summary, = [e for e in events if e['type'] == 'run_summary']
        self.assertEqual((1, 0, 1, 0), tuple(summary[k] for k in
                         ('purged', 'awaiting_cleanup', 'provider_waiting', 'errors')))
        self.assertNotIn('Shared import extras require', self.log.getvalue())
        self.assertNotIn('Scanning: Unknown Album', self.log.getvalue())
        self.assertIn('Ready (Single)', [e['album'] for e in events if e['type'] == 'backup_album'])
        search = mixie._nominate_named_album_releases
        with patch.object(mixie, '_nominate_named_album_releases', wraps=search) as retried:
            self.ingest()
        self.assertEqual(['Waiting'], [c.args[0] for c in retried.call_args_list])
        self.assertFalse(mixie.load_review_queue(), self.log.getvalue())
        self.assertFalse(list(self.inbox.iterdir()))
        self.assertFalse(list(self.stage.rglob('*.flac')))
        self.assertEqual(2, len(list(self.library.rglob('*.flac'))))
        self.assertEqual(2, len(list(self.backup.rglob('*.zip'))))

    def test_finish_previous_loose_batch_offline_without_reimport_or_new_backup(self):
        row = self.retained_batch()
        before = sort.file_manifest(self.library)
        saved = Path(row['library']['path']).stat().st_mtime_ns
        with patch.object(mixie, 'preview_album', side_effect=AssertionError('unexpected scan')), \
             patch.object(sys, 'argv', ['mixie.py', '--finalize-verified', '--allow-source-cleanup']):
            mixie.main()
            mixie.main()
        self.check_waiting()
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertEqual(saved, Path(row['library']['path']).stat().st_mtime_ns)
        self.assertEqual(row, final._state()['finalized'][row['fingerprint']])

    def test_loose_cleanup_requires_authorization_and_preserves_review_choices(self):
        self.retained_batch()
        mixie.finalize_verified_imports()
        self.assertTrue((self.inbox/'a.flac').is_file())
        issue, = mixie.load_review_queue()
        issue['manual_fields'] = {'title': 'My decision'}
        mixie.save_review_queue([issue])
        mixie.finalize_verified_imports(allow_source_cleanup=True)
        self.assertTrue((self.inbox/'a.flac').is_file())
        self.assertEqual(issue['manual_fields'], mixie.load_review_queue()[0]['manual_fields'])

    def test_finish_backlog_keeps_unresolved_song_and_retires_only_newly_backed_up_track(self):
        with patch.object(final, '_write_zip', side_effect=OSError('disk full')):
            self.mixed_batch()
        self.assertEqual(2, len(list(self.inbox.iterdir())))
        self.assertTrue(any(mixie._archive_pending(q) for q in mixie.load_review_queue()))
        self.assertEqual((1, []), mixie.finalize_verified_imports(allow_source_cleanup=True))
        self.check_waiting()

    def test_manual_review_survives_independent_cleanup(self):
        self.loose('Ready', filename='a.flac')
        self.loose('Overture', filename='part.flac', position='1/8')
        self.ingest()
        self.assertEqual(['part.flac'], [p.name for p in self.inbox.iterdir()], self.log.getvalue())
        issue, = mixie.load_review_queue()
        self.assertEqual('needs_review', issue['status'])
        self.assertEqual(mixie.review_fingerprint(issue), issue['source_fingerprint'])
        self.assertTrue((self.stage/'Unsorted/part.flac').is_file())
        self.assertEqual(1, len(list(self.library.rglob('*.flac'))))

    def test_loose_cleanup_checks_every_copy_before_moving(self):
        row = self.retained_batch()
        for path in (self.inbox/'a.flac', Path(row['sources'][0]['stage'])/'a.flac',
                     self.stage/'Unsorted/a.flac', self.stage/'Unsorted/b.flac',
                     next(self.library.rglob('*.flac')), Path(row['library']['path'])):
            with self.subTest(path=path):
                original = path.read_bytes()
                # Trailing data alone can leave all ZIP members intact.
                path.write_bytes(b'corrupt' if path.suffix == '.zip' else original + b'changed')
                _, problems = mixie.finalize_verified_imports(allow_source_cleanup=True)
                self.assertTrue(problems)
                self.assertIsNone(final._state()['active'])
                self.assertEqual(2, len(list(self.inbox.iterdir())))
                self.assertEqual(2, len(list((self.stage/'Unsorted').rglob('*.flac'))))
                path.write_bytes(original)

    def test_loose_cleanup_resumes_from_quarantine_and_interrupted_index_update(self):
        row = self.retained_batch()
        rename = os.rename
        def interrupt(source, target):
            rename(source, target)
            if Path(target).parent.name == 'working':
                raise OSError('power lost')

        with patch.object(os, 'rename', side_effect=interrupt):
            _, problems = mixie.finalize_verified_imports(allow_source_cleanup=True)
        self.assertTrue(problems)
        self.assertEqual('prepared', final._state()['active']['phase'])
        self.assertFalse(final.resume_cleanup())
        path = Path(row['library']['path'])
        data = path.read_bytes()
        path.write_bytes(b'damaged')
        with self.assertRaises(final.FINALIZATION_ERRORS):
            final.resume_cleanup(allow_source_cleanup=True)
        path.write_bytes(data)
        with patch.object(staging, '_save', side_effect=OSError('interrupted index')), \
             self.assertRaisesRegex(OSError, 'interrupted index'):
            final.resume_cleanup(allow_source_cleanup=True)
        self.assertEqual('purging', final._state()['active']['phase'])
        self.assertTrue(final.resume_cleanup(allow_source_cleanup=True))
        self.check_waiting()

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
        self.assertEqual('Opening', observed['proposed'])
        self.assertEqual('Opening (Single)', observed['library_verified'])

    def test_two_untagged_songs_supplied_as_one_album_stay_together(self):
        self.loose('Opening', folder='Collection', filename='first.flac')
        self.loose('Closing', folder='Collection', filename='last.flac')
        self.ingest()
        self.assertTrue(mixie.load_review_queue(), self.log.getvalue())
        self.assertFalse(list(self.library.rglob('*.flac')))
