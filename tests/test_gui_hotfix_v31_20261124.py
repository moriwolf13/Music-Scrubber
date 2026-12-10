"""Headless regression tests for v3.1 GUI event wiring.

These validate the actual event handler even where optional Textual is not
installed. They neither import MIXIE's ingest engine nor inspect user music.
"""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'src' / 'mixie_gui.py'


class FakeCard:
    def __init__(self, record, key, number, palette, *, expanded=True):
        self.record = record
        self.key = key
        self.number = number
        self.expanded = expanded
        self.refreshes = 0

    def refresh_view(self):
        self.refreshes += 1


class FakeList:
    def __init__(self):
        self.cards = []

    def mount(self, card):
        self.cards.append(card)


class FakeVertical:
    pass


def event_handler():
    tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
    gui = next(node for node in tree.body if isinstance(node, ast.ClassDef)
               and node.name == 'MixieGUI')
    method = next(node for node in gui.body if isinstance(node, ast.FunctionDef)
                  and node.name == '_consume_event')
    minimal = ast.Module(body=[ast.ClassDef(name='Handler', bases=[], keywords=[],
                                           body=[method], decorator_list=[])], type_ignores=[])
    namespace = {'AlbumCard': FakeCard, 'Vertical': FakeVertical, '_state': lambda status: (status, '')}
    exec(compile(ast.fix_missing_locations(minimal), str(SOURCE), 'exec'), namespace)
    return namespace['Handler']


class FakeGUI(event_handler()):
    def __init__(self):
        self._scanned = set()
        self._albums = {}
        self._album_cards = {}
        self._card_serial = 0
        self._album_position = (1, 2)
        self._current_album_id = None
        self._shown_album_id = None
        self._line_album_title = None
        self._line_album_id = None
        self._line_album_buffer = []
        self._follow_live = True
        self._legacy_album_title = ''
        self.album_active = False
        self.mixie_palette = {'accent': '#44e8f2'}
        self.list = FakeList()
        self.after_refresh = 0

    def query_one(self, selector, widget_type):
        assert selector == '#album-list' and widget_type is FakeVertical
        return self.list

    def call_after_refresh(self, callback):
        self.after_refresh += 1

    def _step_progress(self, *args):
        pass

    def _run_progress(self):
        pass

    def _scroll_live(self):
        pass


class EventHandlerRegressions(unittest.TestCase):
    def test_album_start_mounts_one_card_and_accepts_tag_changes(self):
        app = FakeGUI()
        start = {'v': 1, 'type': 'album_start', 'album_id': 'album-one',
                 'album': 'Americana', 'tags': {'album_artist': 'The Offspring'},
                 'tracks': [{'id': 'track-one', 'filename': '01.flac',
                             'tags': {'title': 'Welcome'}}]}
        app._consume_event(start)
        self.assertEqual(1, len(app.list.cards))
        self.assertEqual('album-one', app._current_album_id)
        self.assertEqual('album-one', app._shown_album_id)
        self.assertEqual('Americana', app._albums['album-one']['album'])
        self.assertEqual((1, 2), (app.list.cards[0].record['number'],
                                  app.list.cards[0].record['total']))
        app._consume_event({'v': 1, 'type': 'tag_changes', 'status': 'proposed',
                            'changes': [{'id': 'track-one', 'field': 'artist',
                                         'old': 'X', 'new': 'The Offspring'}]})
        self.assertEqual('The Offspring', app._albums['album-one']['tracks'][0]['changes'][0]['new'])
        app._consume_event(start)
        self.assertEqual(1, len(app.list.cards), 'Duplicate album_start must not erase history')
        self.assertEqual(1, len(app._albums['album-one']['tracks'][0]['changes']))

    def test_late_result_updates_previous_album_not_current(self):
        app = FakeGUI()
        for i in (1, 2):
            app._album_position = (i, 2)
            app._consume_event({'type': 'album_start', 'album_id': f'album-{i}',
                                'album': f'Album {i}', 'tracks': []})
        app._consume_event({'type': 'album_result', 'album_id': 'album-1',
                            'status': 'needs_review', 'reason': 'No release proof'})
        self.assertEqual('needs_review', app._albums['album-1']['state'])
        self.assertFalse(app._album_cards['album-1'].expanded)
        self.assertEqual('scanning', app._albums['album-2']['state'])

    def test_invalid_event_does_not_create_card(self):
        app = FakeGUI()
        app._consume_event({'type': 'album_start', 'album_id': None, 'tracks': []})
        app._consume_event({'type': 'tag_changes', 'status': 'proposed', 'changes': []})
        self.assertEqual([], app.list.cards)

    def test_compact_navigation_and_archive_completion_order(self):
        src = SOURCE.read_text(encoding='utf-8')
        self.assertIn('#nav-title { height: 1;', src)
        self.assertIn('margin: 0; padding: 0 1; border: none;', src)
        self.assertLess(src.index("if stripped == 'Archiving and finalizing verified albums complete'"),
                        src.index("elif stripped.startswith('Archiving and finalizing')"))


if __name__ == '__main__':
    unittest.main()
