"""Offline contracts for local settings and the non-destructive terminal menus."""
import io
from contextlib import nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import mixie_config as config
import mixie
import mixie_settings
import mixie_terminal


class SettingsConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'MIXIE-Lab' / 'Scrubber'
        self.root.mkdir(parents=True)
        (self.root / 'Inbox').mkdir()
        (self.root.parent / 'Music Library').mkdir()
        self.overrides = mock.patch.multiple(config, ROOT=self.root, SETTINGS_PATH=self.root / '.mixie-settings.json')
        self.overrides.start()
        self.addCleanup(self.overrides.stop)

    def test_fresh_install_defaults_and_never_writes_file(self):
        data = config.load()
        self.assertEqual(data['inbox'], str(self.root / 'Inbox'))
        self.assertEqual(data['music_library'], str(self.root.parent / 'Music Library'))
        self.assertFalse(config.SETTINGS_PATH.exists())

    def test_save_is_atomic_and_restricts_permissions(self):
        data = config.load()
        data['review_timeout_seconds'] = 42
        config.save(data)
        self.assertEqual(json.loads(config.SETTINGS_PATH.read_text()), data)
        self.assertEqual(config.SETTINGS_PATH.stat().st_mode & 0o777, 0o600)
        self.assertEqual(config.load()['review_timeout_seconds'], 42)

    def test_drag_drop_quoted_escaped_raw_and_file_uri(self):
        folder = Path(self.temporary.name) / 'My Music Downloads'
        folder.mkdir()
        for raw in (str(folder), f"'{folder}'", str(folder).replace(' ', '\\ '), folder.as_uri()):
            self.assertEqual(config.parse_dropped_path(raw), str(folder))

    def test_default_directory_can_be_created_later(self):
        (self.root.parent / 'Music Library').rmdir()
        config.save(config.load())
        self.assertFalse((self.root.parent / 'Music Library').exists())

    def test_reject_control_characters_in_directory(self):
        with self.assertRaises(ValueError):
            config.parse_dropped_path(str(self.root / 'Folder\x1b[3m'))

    def test_reject_symlink_and_bad_directory(self):
        other = Path(self.temporary.name) / 'target'
        other.mkdir()
        linked = Path(self.temporary.name) / 'shortcut'
        linked.symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            config.parse_dropped_path(str(linked))
        with self.assertRaises(ValueError):
            config.parse_dropped_path(str(other / 'not-here'))

    def test_reject_project_or_overlapping_music_paths(self):
        data = config.load()
        for path in (str(self.root), str(self.root / 'src'), str(self.root.parent)):
            changed = dict(data, inbox=path)
            with self.assertRaises(ValueError):
                config.validate(changed, require_paths=False)
        data['music_library'] = str(self.root / 'Inbox')
        with self.assertRaises(ValueError):
            config.validate(data)

    def test_settings_menu_can_change_inbox_without_moving_files(self):
        original = self.root / 'Inbox' / 'untouched.zip'
        original.write_bytes(b'download')
        folder = Path(self.temporary.name) / 'New Inbox'
        folder.mkdir()
        answers = iter(['1', str(folder), 'CHANGE'])
        output = []
        self.assertTrue(mixie_settings.settings_menu(read=lambda _: next(answers), write=output.append))
        self.assertEqual(config.load()['inbox'], str(folder))
        self.assertEqual(original.read_bytes(), b'download')

    def test_cancel_requires_no_changes(self):
        answers = iter(['1', str(self.root.parent / 'Music Library'), '0'])
        output = []
        self.assertFalse(mixie_settings.settings_menu(read=lambda _: next(answers), write=output.append))
        self.assertFalse(config.SETTINGS_PATH.exists())

    def test_theme_change_saved_and_reloaded(self):
        answers = iter(['3', '1', '#AF34CD', '0', '0'])
        output = []
        self.assertFalse(mixie_settings.settings_menu(read=lambda _: next(answers), write=output.append))
        self.assertEqual(config.load()['theme']['header'], '#AF34CD')

    def test_reject_invalid_hex_and_timeout(self):
        data = config.load()
        data['theme']['gold'] = '#hello!'
        with self.assertRaises(ValueError):
            config.validate(data)
        data = config.load()
        data['review_timeout_seconds'] = 0
        with self.assertRaises(ValueError):
            config.validate(data)

    def test_reject_corrupted_or_linked_settings_state(self):
        config.SETTINGS_PATH.write_text('not-json')
        with self.assertRaises(json.JSONDecodeError):
            config.load()
        config.SETTINGS_PATH.unlink()
        outside = Path(self.temporary.name) / 'outside'
        outside.write_text('{}')
        config.SETTINGS_PATH.symlink_to(outside)
        with self.assertRaises(ValueError):
            config.load()
        with self.assertRaises(ValueError):
            config.save(config.defaults())
        self.assertEqual(outside.read_text(), '{}')

    def test_main_menu_exit_is_zero_and_last_in_both_modes(self):
        for import_first, last_choice in ((True, 7), (False, 6)):
            with self.subTest(import_first=import_first):
                lines = []
                prompts = []
                with mock.patch.object(mixie, '_import_first_enabled', return_value=import_first), \
                     mock.patch.object(mixie, '_active_review_count', return_value=5), \
                     mock.patch.object(mixie.terminal, 'header'), \
                     mock.patch.object(mixie, 'print', side_effect=lambda line: lines.append(line)), \
                     mock.patch.object(mixie, 'input', side_effect=lambda prompt: prompts.append(prompt) or '0'):
                    self.assertEqual(mixie._main_choice(), '0')
                printed = '\n'.join(lines)
                self.assertTrue(printed.endswith('0. Exit'))
                self.assertIn('4. Review Pending Albums (5)', printed)
                self.assertIn(f'{last_choice}. Diagnostics', printed)
                self.assertNotIn('6. Exit', printed)
                self.assertNotIn('5. Exit', printed)
                self.assertEqual(prompts, [f'\nSelect an option (0-{last_choice}): '])

    def test_zero_exits_without_running_ingest(self):
        with mock.patch.object(mixie, '_main_choice', return_value='0'), \
             mock.patch.object(mixie, '_main') as handler, \
             mock.patch.object(mixie.sys, 'argv', ['mixie.py']):
            mixie.main()
            handler.assert_not_called()

    def test_settings_and_diagnostics_dispatch_in_both_modes(self):
        for import_first, setting, diagnostic in ((True, '6', '7'), (False, '5', '6')):
            for choice in (setting, diagnostic):
                with self.subTest(import_first=import_first, choice=choice), \
                     mock.patch.object(mixie, '_main_choice', return_value=choice), \
                     mock.patch.object(mixie, '_import_first_enabled', return_value=import_first), \
                     mock.patch.object(mixie, '_main') as ingest, \
                     mock.patch.object(mixie, 'ingest_session', side_effect=nullcontext), \
                     mock.patch.object(mixie, '_run_diagnostics') as diagnostics, \
                     mock.patch.object(mixie_settings, 'settings_menu', return_value=False) as settings, \
                     mock.patch.object(mixie.sys, 'argv', ['mixie.py']):
                    mixie.main()
                    ingest.assert_not_called()
                    if choice == setting:
                        settings.assert_called_once_with()
                        diagnostics.assert_not_called()
                    else:
                        diagnostics.assert_called_once_with()
                        settings.assert_not_called()

    def test_direct_main_zero_is_goodbye(self):
        with mock.patch.object(mixie.sys, 'argv', ['mixie.py']), \
             mock.patch.object(mixie, 'print') as printed:
            mixie._main(selection='0')
            printed.assert_called_with('\nGoodbye!')

    def test_gold_theme_is_clearly_labeled_without_changing_saved_key(self):
        state = config.load()
        initial = state['theme']['gold']
        output = []
        self.assertFalse(mixie_settings._theme_menu(state, read=lambda _: '0', write=output.append))
        self.assertTrue(any('Progress & Duplicate Highlights' in line and initial in line
                            for line in output))
        self.assertTrue(any('progress bars and duplicate-delivery notices' in line
                            for line in output))
        self.assertFalse(config.SETTINGS_PATH.exists())
        answers = iter(['3', '#FACADE', '0'])
        self.assertTrue(mixie_settings._theme_menu(state, read=lambda _: next(answers), write=lambda _: None))
        self.assertEqual(config.load()['theme']['gold'], '#FACADE')

    def test_non_tty_prompt_uses_existing_input(self):
        self.assertEqual(mixie_terminal.review_prompt_with_timeout('?', seconds=5,
                         reader=lambda message: 'n', stdin=io.StringIO()), 'n')

    def test_tty_prompt_timeout_leaves_review_untouched(self):
        class FakeTTY:
            def isatty(self): return True
            def readline(self): raise AssertionError('Must not read when select times out')
        captured = []
        with mock.patch.object(mixie_terminal.select, 'select', return_value=([], [], [])):
            self.assertEqual(mixie_terminal.review_prompt_with_timeout('Review? ', seconds=5,
                             stdin=FakeTTY(), writer=captured.append), '')
        self.assertTrue(any('postponed' in text.lower() for text in captured))


if __name__ == '__main__':
    unittest.main()
