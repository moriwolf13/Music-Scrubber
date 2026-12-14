"""Safety contract for the optional GUI and its existing-engine bridge."""
import ast
import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]


def bridge_functions():
    """Test actual pure GUI functions even when optional Textual is absent."""
    body = ast.parse((SOURCE / 'src/mixie_gui.py').read_text(encoding='utf-8')).body
    names = {'clean_output', 'pending_reviews', 'child_command'}
    nodes = [node for node in body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in nodes} == names
    compiled = compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), 'src/mixie_gui.py', 'exec')
    namespace = {'Path': Path, 're': re, 'json': json, 'sys': sys,
                 'ANSI': re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')}
    exec(compiled, namespace)
    return namespace


class ShellBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mixie-gui-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'Scrubber'
        self.root.mkdir()
        self.helpers = bridge_functions()
        self.helpers['ROOT'] = self.root

    def test_gui_lives_in_one_separate_module(self):
        source = (SOURCE / 'src/gui/window.py').read_text(encoding='utf-8')
        launcher = (SOURCE / 'mixie.py').read_text(encoding='utf-8')
        self.assertIn('class Window(QMainWindow):', source)
        self.assertIn('from gui.window import launch', launcher)
        self.assertIn('runpy.run_path', launcher)  # Existing CLI stays intact.
        self.assertNotIn('import mixie_gui', (SOURCE / 'src/mixie.py').read_text(encoding='utf-8'))

    def test_omniwolf_dashboard_keeps_functional_navigation(self):
        source = (SOURCE / 'src/mixie_gui.py').read_text(encoding='utf-8')
        for label in ('OMNIWOLF  //  CONTROL', 'AUTO-INGEST  //  LIVE WORKFLOW',
                      'Follow Live', 'Settings', 'Auto-Ingest'):
            self.assertIn(label, source)
        for name in ('ingest', 'repair', 'review', 'backup', 'settings',
                     'quick', 'full', 'retest', 'exit', 'timeline', 'album-list',
                     'copy-run', 'copy-album', 'review-now', 'review-later'):
            self.assertIn(f"id='{name}'", source)
        self.assertIn('#sidebar Button:focus', source)
        self.assertIn("theme['accent']", source)
        self.assertIn("self.app.pop_screen()", source)

    def test_ingest_uses_one_shot_existing_engine_without_shell(self):
        args, input_text = self.helpers['child_command']('ingest')
        self.assertEqual(args[1:3], ['-u', '-B'])
        self.assertEqual(args[-2:], [str(self.root / 'mixie.py'), '--auto-ingest'])
        self.assertIsNone(input_text)

    def test_review_entry_does_not_start_ingest(self):
        source = (SOURCE / 'src/mixie.py').read_text(encoding='utf-8')
        self.assertIn("if arguments == ['--review-pending']:", source)
        self.assertIn("return _main('4', allow_source_cleanup=False)", source)
        source = (SOURCE / "src/ingest/workflow.py").read_text(encoding="utf-8")
        self.assertIn("args in (['--auto-ingest'], ['--review-pending'])", source)

    def test_diagnostics_only_known_isolated_runners(self):
        for name in ('run_quick.py', 'run_isolated.py'):
            (self.root / 'tests').mkdir(exist_ok=True)
            (self.root / 'tests' / name).write_text('# test')
        self.assertEqual(self.helpers['child_command']('quick')[0][-1], str(self.root / 'tests/run_quick.py'))
        self.assertEqual(self.helpers['child_command']('full')[0][-1], str(self.root / 'tests/run_isolated.py'))
        with self.assertRaises(ValueError):
            self.helpers['child_command']('delete')

    def test_retest_commands_have_fixed_arguments(self):
        runner = self.root / 'src' / 'mixie_retest.py'
        runner.parent.mkdir()
        runner.write_text('# verified test entrypoint')
        existing_command, _ = self.helpers['child_command']('retest_preview_existing')
        self.assertEqual(existing_command[-2:], [str(runner), '--preview-existing-inbox'])
        existing_command, _ = self.helpers['child_command']('retest_prepare_existing')
        self.assertEqual(existing_command[-3:], [str(runner), '--prepare-existing-inbox', 'RESET FOR RETEST'])
        command, input_text = self.helpers['child_command']('retest_preview')
        self.assertEqual(command[-2:], [str(runner), '--preview-library'])
        self.assertIsNone(input_text)
        command, input_text = self.helpers['child_command']('retest_prepare')
        self.assertEqual(command[-3:], [str(runner), '--prepare-library', 'RESET FOR RETEST'])
        self.assertIsNone(input_text)

    def test_unsafe_runner_link_is_rejected(self):
        (self.root / 'tests').mkdir()
        # A link to another file inside the disposable workspace is enough
        # to test runner rejection without crossing the test sandbox.
        alternate = self.root / 'tests' / 'alternate_runner.py'
        alternate.write_text('# decoy runner\n', encoding='utf-8')
        (self.root / 'tests/run_quick.py').symlink_to(alternate)
        with self.assertRaises(ValueError):
            self.helpers['child_command']('quick')

    def test_pending_review_filters_retired_archives_and_other_directories(self):
        (self.root / '.staging' / 'A').mkdir(parents=True)
        (self.root / '.staging' / 'B').mkdir()
        record = {'version': 1, 'issues': [
            {'import_name': 'A', 'album': 'Alpha', 'status': 'needs_review'},
            {'import_name': 'B', 'album': 'Beta', 'review_status': 'reviewed'},
            {'import_name': 'A', 'album': 'Archived', 'status': 'archive_pending'},
            {'import_name': '../../secrets', 'album': 'Outside'},
            {'import_name': 'Gone', 'album': 'Retired'},
        ]}
        (self.root / '.needs_review.json').write_text(json.dumps(record))
        self.assertEqual([x['album'] for x in self.helpers['pending_reviews']()], ['Alpha'])

    def test_symlinked_review_state_rejected(self):
        target = self.root / 'other.json'
        target.write_text('{"issues":[]}')
        (self.root / '.needs_review.json').symlink_to(target)
        with self.assertRaises(ValueError):
            self.helpers['pending_reviews']()

    def test_ansi_controls_are_stripped(self):
        cleaned = self.helpers['clean_output']('\x1b[31mAlbum\x1b[0m\x00\x1b]0;secret\x07')
        self.assertEqual(cleaned, 'Album?')


@unittest.skipUnless(importlib.util.find_spec('textual'), 'Textual is an optional GUI dependency')
class TextualScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_and_settings_mount_headlessly(self):
        sys.path.insert(0, str(SOURCE / 'src'))
        try:
            from mixie_gui import MixieGUI, Settings
            app = MixieGUI()
            async with app.run_test(size=(118, 48)) as pilot:
                self.assertIn('Auto-Ingest', str(app.query_one('#ingest').label))
                await pilot.click('#settings')
                self.assertIsInstance(app.screen, Settings)
                # The action bar must remain outside the scrollable form,
                # so mouse navigation never depends on scroll position.
                back = app.screen.query_one('#back')
                self.assertEqual(back.parent.id, 'settings-buttons')
                self.assertIsInstance(back.parent.parent, Settings)
                await pilot.click('#back')
                self.assertNotIsInstance(app.screen, Settings)
                self.assertIsNotNone(app.query_one('#ingest'))
        finally:
            sys.path.remove(str(SOURCE / 'src'))

    async def test_retest_requires_preview_and_typed_confirmation(self):
        sys.path.insert(0, str(SOURCE / 'src'))
        try:
            from mixie_gui import MixieGUI, Retest
            from textual.widgets import Button
            app = MixieGUI()
            async with app.run_test(size=(110, 38)) as pilot:
                await pilot.click('#retest')
                self.assertIsInstance(app.screen, Retest)
                prepare = app.screen.query_one('#prepare-retest', Button)
                self.assertTrue(prepare.disabled)
                self.assertIsNotNone(app.screen.query_one('#preview-retest', Button))
                await pilot.click('#back')
                self.assertNotIsInstance(app.screen, Retest)
        finally:
            sys.path.remove(str(SOURCE / 'src'))

    async def test_settings_back_stays_visible_on_compact_terminal(self):
        sys.path.insert(0, str(SOURCE / 'src'))
        try:
            from mixie_gui import MixieGUI, Settings
            app = MixieGUI()
            async with app.run_test(size=(80, 24)) as pilot:
                # The real Settings and Exit buttons must be reachable by mouse
                # on a 24-row terminal, without scrolling the navigation.
                nav = app.query_one('#settings')
                self.assertGreater(nav.region.height, 0)
                self.assertLess(nav.region.y + nav.region.height, 24)
                exit_button = app.query_one('#exit')
                self.assertLess(exit_button.region.y + exit_button.region.height, 24)
                await pilot.click('#settings')
                self.assertIsInstance(app.screen, Settings)
                back = app.screen.query_one('#back')
                self.assertEqual(back.parent.id, 'settings-buttons')
                self.assertLess(back.region.y + back.region.height, 24)
                await pilot.click('#back')
                self.assertNotIsInstance(app.screen, Settings)
        finally:
            sys.path.remove(str(SOURCE / 'src'))


if __name__ == '__main__':
    unittest.main()
