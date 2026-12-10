"""Isolated GUI telemetry/recorder checks; no music, providers or user files."""
from pathlib import Path
import json
import os
import stat
import contextlib
import io
from unittest.mock import patch
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
import mixie_events
from mixie_runlog import RunRecorder


class EventContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='mixie-gui-event-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_album_snapshot_preserves_per_track_original_tags(self):
        rows = [dict(path=self.root / (name + '.flac'), album=['Example'],
                     album_artist=['A'], date=['2026'], genre=['Synthwave'],
                     title=[name], artist=['A'], track_total=['2'])
                for name in ('One', 'Two')]
        source = {'album': 'Example', 'tracks': rows}
        snapshot = mixie_events.album_snapshot(source)
        self.assertEqual(2, snapshot['track_count'])
        self.assertEqual('A', snapshot['tags']['album_artist'])
        self.assertEqual('2026', snapshot['tags']['date'])
        self.assertEqual('One', snapshot['tracks'][0]['tags']['title'])
        self.assertEqual(mixie_events.album_key(source), snapshot['album_id'])
        self.assertNotIn(str(self.root), json.dumps(snapshot))

    def test_mixed_metadata_is_not_presented_as_consensus(self):
        snapshot = mixie_events.album_snapshot({'album':'Various', 'tracks': [
            {'path':str(self.root/'a.flac'), 'genre':['Rock']},
            {'path':str(self.root/'b.flac'), 'genre':['Electronic']}]})
        self.assertEqual('[mixed]', snapshot['tags']['genre'])

    def test_emit_never_writes_to_stdout_in_cli(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('MIXIE_EVENT_FD', None)
            with contextlib.redirect_stdout(io.StringIO()) as visible:
                mixie_events.emit('event', value='hello')
                print('NORMAL OUTPUT')
            self.assertEqual('NORMAL OUTPUT\n', visible.getvalue())

    @unittest.skipUnless(os.name == 'posix', 'Pipe transport requires POSIX FD inheritance')
    def test_emit_pipe_event_is_separate_from_console(self):
        read_fd, write_fd = os.pipe()
        previous = os.environ.get('MIXIE_EVENT_FD')
        try:
            os.environ['MIXIE_EVENT_FD'] = str(write_fd)
            with contextlib.redirect_stdout(io.StringIO()) as visible:
                mixie_events.emit('pass', number=2, label='Edition')
                print('CONSOLE')
            os.close(write_fd)
            write_fd = -1
            with os.fdopen(read_fd, 'rb') as events:
                read_fd = -1
                event = json.loads(events.readline())
            self.assertEqual('CONSOLE\n', visible.getvalue())
            self.assertEqual({'v':1, 'type':'pass', 'number':2, 'label':'Edition'}, event)
        finally:
            if previous is None:
                os.environ.pop('MIXIE_EVENT_FD', None)
            else:
                os.environ['MIXIE_EVENT_FD'] = previous
            if read_fd >= 0: os.close(read_fd)
            if write_fd >= 0: os.close(write_fd)

    @unittest.skipUnless(os.name == 'posix', 'Pipe transport requires POSIX FD inheritance')
    def test_all_tag_proposals_are_emitted_even_if_printout_is_condensed(self):
        import contextlib
        import io
        import mixie_terminal
        tracks = [dict(path=str(self.root / f'{i:02}.flac'), title=[f'Source {i}'])
                  for i in range(7)]
        proposals = [{'path': row['path'], 'field': 'title', 'value': f'Proposed {index}'}
                     for index, row in enumerate(tracks)]
        read_fd, write_fd = os.pipe()
        previous = os.environ.get('MIXIE_EVENT_FD')
        try:
            os.environ['MIXIE_EVENT_FD'] = str(write_fd)
            with contextlib.redirect_stdout(io.StringIO()) as visible:
                mixie_terminal.show_proposed_changes(
                    tracks, identities={}, proposals=proposals,
                    edits={'album': {}, 'tracks': {}}, album='Example')
            os.close(write_fd)
            write_fd = -1
            with os.fdopen(read_fd, 'rb') as events:
                read_fd = -1
                event = json.loads(events.readline())
            self.assertEqual('tag_changes', event['type'])
            self.assertEqual('proposed', event['status'])
            self.assertEqual(7, len(event['changes']))
            self.assertIn('...and 1 more tracks', visible.getvalue())
        finally:
            if previous is None:
                os.environ.pop('MIXIE_EVENT_FD', None)
            else:
                os.environ['MIXIE_EVENT_FD'] = previous
            if read_fd >= 0: os.close(read_fd)
            if write_fd >= 0: os.close(write_fd)


class RecorderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='mixie-runlog-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'Scrubber'
        self.root.mkdir()

    def test_recorder_keeps_complete_text_and_structured_events(self):
        log = RunRecorder(self.root, 'ingest')
        try:
            log.write_text('A\n\n')
            log.write_text('B\n')
            log.write_event({'v':1, 'type':'pass', 'number':2})
            self.assertEqual('A\n\nB\n', log.read_text())
            self.assertEqual('pass', json.loads(log.events_path.read_text().strip())['type'])
            self.assertEqual(0o600, stat.S_IMODE(log.text_path.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(log.events_path.stat().st_mode))
        finally:
            log.close()

    def test_symlinked_log_directory_is_rejected(self):
        target = self.root / 'elsewhere'
        target.mkdir()
        (self.root / '.mixie_logs').symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            RunRecorder(self.root, 'ingest')

    def test_run_files_are_unique_and_not_overwritten(self):
        first, second = RunRecorder(self.root, 'ingest'), RunRecorder(self.root, 'ingest')
        try:
            self.assertNotEqual(first.text_path, second.text_path)
            first.write_text('first\n')
            second.write_text('second\n')
            self.assertEqual('first\n', first.read_text())
        finally:
            first.close()
            second.close()


@unittest.skipUnless(__import__('importlib').util.find_spec('textual'),
                     'Textual is an optional GUI dependency')
class TextualEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_display_and_copy_controls_mount(self):
        from mixie_gui import MixieGUI
        from textual.widgets import Button
        app = MixieGUI()
        async with app.run_test(size=(118, 48)):
            for item in ('follow-live', 'copy-album', 'copy-run', 'save-log',
                         'review-now', 'review-later'):
                self.assertIsNotNone(app.query_one('#' + item, Button))
            snapshot = mixie_events.album_snapshot({'album':'Demo', 'tracks':[
                {'path':'/tmp/example.flac', 'album':['Demo'],
                 'album_artist':['Original Artist'], 'title':['Song']}]})
            app._consume_event({'v':1, 'type':'album_start', **snapshot})
            app._consume_event({'v':1, 'type':'tag_changes', 'status':'proposed',
                'changes':[{'id':snapshot['tracks'][0]['id'],
                            'field':'album_artist', 'old':'Original Artist',
                            'new':'Correct Artist'}]})
            album = app._albums[snapshot['album_id']]
            self.assertEqual('Demo', album['album'])
            self.assertEqual('Correct Artist', album['tracks'][0]['changes'][0]['new'])
            self.assertEqual('proposed', album['tracks'][0]['changes'][0]['status'])


if __name__ == '__main__':
    unittest.main()
