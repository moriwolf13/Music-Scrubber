"""Isolated OMNIWOLF album UI tests; no real music, providers or app writes."""
from pathlib import Path
import importlib.util
import io
import sys
import unittest

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
from mixie_gui_presentation import album_fields, format_album_report, render_album
from rich.console import Console


def make_album(state='needs_review'):
    return {
        'album': 'Sex, Death & The Infinite Void', 'state': state,
        'pass': 'PASS 2/4 — Album context', 'stage': 'Checking editions 8/8',
        'reason': 'No complete release mapping',
        'tags': {'album': 'Sex, Death & The Infinite Void', 'album_artist': 'Creeper'},
        'tracks': [
            {'id': 'first', 'filename': 'Annabelle.flac',
             'tags': {'album': 'Sex, Death & The Infinite Void', 'album_artist': 'Creeper',
                      'title': 'Annabelle', 'artist': 'Creeper', 'genre': 'Alternative & Indie'},
             'state': 'candidate_match', 'changes': []},
            {'id': 'second', 'filename': 'The Crown of Life.flac',
             'tags': {'album': 'Sex, Death & The Infinite Void', 'album_artist': 'Creeper',
                      'title': 'The Crown of Life', 'artist': 'Creeper', 'genre': 'Alternative & Indie'},
             'state': 'needs_review', 'changes': []},
        ],
        'lines': ['Needs review: Sex, Death & The Infinite Void'],
    }


class AlbumPresentationTests(unittest.TestCase):
    def render(self, album):
        output = io.StringIO()
        console = Console(file=output, force_terminal=True, color_system='truecolor', width=105)
        for pane in render_album(album):
            console.print(pane)
        return output.getvalue()

    def test_album_preview_uses_colored_statuses_and_no_repeated_source_markers(self):
        output = self.render(make_album())
        self.assertIn('NEEDS REVIEW', output)
        self.assertIn('MATCHED · PRELIM', output)
        self.assertIn('TRACK INSPECTION / 02', output)
        self.assertIn('ALBUM METADATA', output)
        self.assertNotIn('[SOURCE]', output)
        self.assertIn('\x1b[', output)
        self.assertIn('38;2;96;212;160', output)  # Green matched tracks
        self.assertIn('38;2;223;180;94', output)   # Amber review status
        self.assertIn('38;2;255;113;135', self.render(make_album('blocked')))  # Red errors

    def test_field_updates_show_original_and_proposed_not_verified(self):
        album = make_album()
        album['tracks'][0]['changes'].append({'field': 'genre', 'old': 'Alternative & Indie',
                                              'new': 'Rock', 'status': 'proposed'})
        summary = next(row for row in album_fields(album) if row['field'] == 'genre')
        self.assertEqual('Mixed across tracks', summary['value'])
        self.assertEqual('proposed', summary['status'])
        text = format_album_report(album)
        self.assertIn('↳ Genre: Alternative & Indie → Rock  [PROPOSED]', text)
        self.assertNotIn('VERIFIED TAG', text)

    def test_verified_tag_is_not_release_verification(self):
        album = make_album()
        for track in album['tracks']:
            track['changes'].append({'field':'genre','old':'Alternative & Indie',
                                     'new':'Punk Rock','status':'library_verified'})
        self.assertEqual('library_verified', next(
            row for row in album_fields(album) if row['field'] == 'genre')['status'])
        self.assertIn('VERIFIED TAG', format_album_report(album))
        self.assertIn('STATUS  NEEDS REVIEW', format_album_report(album))

    def test_report_has_scope_and_does_not_inject_terminal_markup(self):
        album = make_album()
        album['tracks'][0]['tags']['title'] = '[red]Annabelle[/red]'
        output = self.render(album)
        self.assertIn('[red]Annabelle[/red]', output)
        self.assertIn('STATUS  NEEDS REVIEW', format_album_report(album))


@unittest.skipUnless(importlib.util.find_spec('textual'), 'Textual not installed')
class GUIBoundariesTests(unittest.IsolatedAsyncioTestCase):
    async def test_copy_album_never_contains_next_album(self):
        from mixie_gui import MixieGUI
        from mixie_events import album_snapshot
        app = MixieGUI()
        async with app.run_test(size=(118, 55)):
            one = album_snapshot({'album':'Album One','tracks': [
                {'path':'/tmp/one.flac','title':['One'],'album':['Album One']}]})
            two = album_snapshot({'album':'Album Two','tracks': [
                {'path':'/tmp/two.flac','title':['Two'],'album':['Album Two']}]})
            app._consume_line('Album 1/2\n')
            app._consume_event({'v':1, 'type':'album_start', **one})
            app._consume_line('  M.I.X.I.E.  Scanning: Album One\n')
            app._consume_line('Needs review: Album One\n')
            app._consume_line('Album 2/2\n')
            app._consume_event({'v':1, 'type':'album_start', **two})
            app._consume_line('  M.I.X.I.E.  Scanning: Album Two\n')
            app._consume_line('Needs review: Album Two\n')
            first = format_album_report(app._albums[one['album_id']])
            second = format_album_report(app._albums[two['album_id']])
            self.assertIn('Needs review: Album One', first)
            self.assertNotIn('Album Two', first)
            self.assertIn('Needs review: Album Two', second)


if __name__ == '__main__':
    unittest.main()
