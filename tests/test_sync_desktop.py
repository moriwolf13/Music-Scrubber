"""Exercise the real Qt dialog against a disposable music directory."""
import os
import time
from unittest.mock import patch

from support import WorkspaceCase, make_audio


class DesktopSync(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        try:
            from PySide6.QtWidgets import QApplication
            from mixie_qt import Window
        except ImportError:
            self.skipTest('Native desktop dependencies unavailable')
        self.app = QApplication.instance() or QApplication([])
        self.window = Window()
        self.window.sync.watch.stop()
        self.addCleanup(self.window.deleteLater)
        self.music = self.root/'Player'
        self.music.mkdir()
        make_audio(self.library/'a.flac', artist='Singer', title='Test', album='An Album', tracknumber='1')

    def wait(self, dlg):
        limit = time.monotonic() + 15
        while dlg.task is not None and time.monotonic() < limit:
            self.app.processEvents()
            time.sleep(.005)
        self.assertIsNone(dlg.task)
        self.app.processEvents()

    def test_queued_preview_checks_storage_and_never_transfers_automatically(self):
        import mixie_qt_sync as ui
        with patch.object(ui, 'preferences', return_value=dict(ui.preferences(), busy='Queue')):
            self.window.review.batch_busy = True
            self.window.sync.request()
            dlg = self.window.sync.dialog
            dlg.setup.path.setText(str(self.music))
            dlg.preview()
            self.assertIsNotNone(self.window.sync.queued)
            self.window.review.batch_busy = False
            self.window.sync.poll()
            self.wait(dlg)
            self.assertEqual(dlg.stack.currentIndex(), 1, dlg.status.text())
            self.assertFalse(list(self.music.iterdir()))
            dlg.reject()

    def test_interactive_selection_and_verified_transfer(self):
        import mixie_qt_sync as ui
        self.window.sync.request()
        dlg = self.window.sync.dialog
        dlg.setup.path.setText(str(self.music))
        dlg.setup.form['reserve'].setValue(.01)
        self.assertIn('Dramophone.flac', dlg.setup.example.text())
        dlg.preview_btn.click()
        self.wait(dlg)
        self.assertEqual(dlg.stack.currentIndex(), 1, dlg.status.text())
        self.assertEqual(dlg.review.selection(), {0})
        dlg.review.toggle(ui.UNCHECKED)
        self.assertEqual(dlg.review.selection(), set())
        dlg.review.toggle(ui.CHECKED)
        with patch.object(ui, 'ask', return_value=True):
            dlg.review.proceed.click()
            self.wait(dlg)
        self.assertEqual(dlg.stack.currentIndex(), 3, dlg.status.text())
        self.assertFalse(dlg.report.errors)
        self.assertEqual((self.music/'Singer/An Album/Test.flac').read_bytes(),
                         (self.library/'a.flac').read_bytes())
        dlg.reject()
