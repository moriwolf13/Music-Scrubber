"""Guard against GUI files being silently omitted from isolated diagnostics.

The pretty diagnostic runner deliberately copies only allowlisted source files.
If new GUI dependencies are missing from that list, isolated discovery fails
although normal local GUI tests can pass. This test never accesses user data.
"""
from __future__ import annotations

import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def read_assignment(filename: str, target: str):
    tree = ast.parse((ROOT / 'tests' / filename).read_text(encoding='utf-8'))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(item, ast.Name) and item.id == target for item in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f'{filename} does not declare {target}')


class IsolatedRunnerGUIContractTests(unittest.TestCase):
    def test_gui_dependencies_are_copied_to_disposable_workspace(self):
        selected = set(read_assignment('run_isolated.py', 'SOURCE_FILES'))
        selected.update(read_assignment('run_isolated.py', 'LEGACY_INTERFACES'))
        for name in ('gui/window.py', 'gui/sync.py', 'gui/ingest.py', 'gui/review.py',
                     'mixie_gui.py', 'mixie_gui_presentation.py', 'mixie_retest.py',
                     'mixie_events.py', 'mixie_runlog.py', 'mixie_config.py',
                     'mixie_settings.py'):
            with self.subTest(module=name):
                self.assertIn(name, selected)
                self.assertTrue((ROOT / 'src' / name).is_file())

    def test_quick_diagnostics_includes_new_gui_and_retest_checks(self):
        selected = set(read_assignment('run_quick.py', 'QUICK_MODULES'))
        for test in ('test_gui_shell_20261124',
                     'test_gui_events_20261124',
                     'test_gui_omniwolf_20261124',
                     'test_gui_single_stream_20261124',
                     'test_gui_hotfix_v31_20261124',
                     'test_library_retest_20261124',
                     'test_isolated_runner_gui_contract_20261124'):
            with self.subTest(test=test):
                self.assertIn(test, selected)
                self.assertTrue((ROOT / 'tests' / f'{test}.py').is_file())


if __name__ == '__main__':
    unittest.main()
