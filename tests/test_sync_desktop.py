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
            from gui.window import Window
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
        import gui.sync as ui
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

    def test_h2_preset_and_disabled_device_backup(self):
        self.window.sync.request()
        dlg = self.window.sync.dialog
        dlg.setup.h2()
        opts = dlg.setup.options()
        self.assertTrue(opts.replaygain and opts.external_cover and opts.featured_titles)
        self.assertTrue(dlg.setup.form['featured_leads'].isEnabled())
        self.assertEqual(opts.artwork, 'JPEG')
        self.assertEqual(opts.device_backup, 'Disabled')
        self.assertEqual(opts.backup_keep, 2)
        dlg.reject()

    def test_guest_credit_preview_and_h2_export(self):
        from mutagen import File
        import gui.sync as ui
        path = self.library/'a.flac'
        source = File(path)
        source['artist'] = source['albumartist'] = 'Guest x Lead'
        source.save()
        original = path.read_bytes()
        self.window.sync.request()
        dlg = self.window.sync.dialog
        dlg.setup.path.setText(str(self.music))
        dlg.setup.h2()
        dlg.setup.form['featured_leads'].setText('Lead')
        dlg.setup.form['reserve'].setValue(.01)
        dlg.preview_btn.click()
        self.wait(dlg)
        name = 'Lead/An Album/Test (feat. Guest).flac'
        self.assertEqual(dlg.review.rows[0].text(0), name)
        self.assertFalse(list(self.music.iterdir()))
        with patch.object(ui, 'ask', return_value=True):
            dlg.review.proceed.click()
            self.wait(dlg)
        self.assertFalse(dlg.report.errors)
        copy = File(self.music/name)
        self.assertEqual(copy['artist'], ['Lead'])
        self.assertEqual(copy['albumartist'], ['Lead'])
        self.assertEqual(copy['title'], ['Test (feat. Guest)'])
        self.assertIn('replaygain_track_gain', copy)
        self.assertEqual(path.read_bytes(), original)
        dlg.reject()

    def test_music_and_cover_preserves_player_settings_and_previews_in_place(self):
        from PySide6.QtWidgets import QPushButton
        self.window.sync.request()
        dlg = self.window.sync.dialog
        setup = dlg.setup
        setup.path.setText(str(self.music))
        setup.h2()
        setup.form['reserve'].setValue(.03)
        setup.form['mode'].setCurrentText('Mirror')
        setup.form['empty_trash'].setChecked(True)
        button, = [b for b in setup.findChildren(QPushButton) if b.text() == 'Music + Cover Only']
        button.click()
        opts = setup.options()
        self.assertEqual((opts.mode, opts.empty_trash), ('Update', False))
        self.assertEqual((opts.reserve, opts.artwork), (.03, 'JPEG'))
        self.assertTrue(opts.external_cover and opts.replaygain and opts.omit_single_disc and opts.featured_titles)
        self.assertEqual(opts.folders, ('Album',))
        self.assertEqual(opts.discs, 'Combined')
        self.assertEqual(setup.example.text(), 'Panic/Dramophone.flac')
        dlg.preview_btn.click()
        self.wait(dlg)
        self.assertEqual(dlg.stack.currentIndex(), 1, dlg.status.text())
        self.assertFalse(list(self.music.iterdir()))
        dlg.reject()

    def test_interactive_selection_and_verified_transfer(self):
        import gui.sync as ui
        self.window.sync.request()
        dlg = self.window.sync.dialog
        self.assertIs(self.window.stack.currentWidget(), dlg)
        self.assertFalse(dlg.isWindow())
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

    def test_connection_defaults_to_music_instead_of_scanning_entire_device(self):
        import gui.sync as ui
        subfolder = self.music/'Music'
        subfolder.mkdir()
        make_audio(self.music/'Voice.flac', title='Personal')
        self.window.sync.request(ui.identify(self.music), once=True)
        dlg = self.window.sync.dialog
        self.assertEqual(dlg.setup.path.text(), str(subfolder))
        dlg.preview()
        self.wait(dlg)
        self.assertFalse(dlg.plan.remote)
        self.assertEqual(dlg.review.tree.topLevelItem(0).child(0).text(0), 'Singer')
        dlg.reject()

    def test_profile_remembers_compatibility_changes_only_when_saved(self):
        import gui.sync as ui
        self.window.sync.request()
        dlg = self.window.sync.dialog
        dlg.setup.path.setText(str(self.music))
        dlg.setup.form['artwork'].setCurrentText('JPEG')
        self.assertFalse(dlg.setup.options().featured_titles)
        dlg.setup.form['featured_titles'].setChecked(True)
        dlg.setup.form['featured_leads'].setText('Lead; Another')
        with patch.object(ui.QInputDialog, 'getText', return_value=('H2', True)):
            dlg.setup.save_profile()
        dlg.setup.form['artwork'].setCurrentText('Remove')
        dlg.reject()
        self.window.sync.request()
        dlg = self.window.sync.dialog
        dlg.setup.load(dlg.setup.profile.findText('H2'))
        self.assertEqual(dlg.setup.options().artwork, 'JPEG')
        self.assertTrue(dlg.setup.options().featured_titles)
        self.assertEqual(dlg.setup.options().featured_leads, 'Lead; Another')
        self.assertEqual(dlg.setup.path.text(), str(self.music))
        dlg.reject()
