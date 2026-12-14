"""Native track navigation after saving a recording choice."""
import os
from unittest.mock import patch

import mixie
import mixie_native_worker as worker
import mixie_workstation as desk
from support import WorkspaceCase, make_audio


class NextFlaggedTrack(WorkspaceCase):
    def setUp(self):
        super().setUp()
        try:
            from PySide6.QtWidgets import QApplication, QPushButton
            import gui.window as mixie_qt
        except ImportError:
            self.skipTest('Native Qt dependencies are unavailable.')
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        self.stack.enter_context(patch.object(desk, 'ROOT', self.script))
        self.app = QApplication.instance() or QApplication([])
        self.window = mixie_qt.Window()
        self.addCleanup(self.window.close)
        self.screen = self.window.review
        self.use = next(b for b in self.screen.findChildren(QPushButton) if b.text()=='Use choice')
        self.stack.enter_context(patch.object(self.window, 'job', side_effect=self.run_worker))

    def run_worker(self, request, done, failed=None):
        self.window.busy(True)
        try:
            result = worker.execute(request)
        except (ValueError, OSError, RuntimeError) as exc:
            self.window.busy(False)
            (failed or self.window.error)(str(exc))
            return
        self.window.busy(False)
        done(result)

    def open_album(self, numbers, flagged, resolved=()):
        self.paths = [f'Drop/take-{i}.flac' for i in range(1,len(numbers)+1)]
        evidence = []
        for i,(path,number) in enumerate(zip(self.paths,numbers),1):
            make_audio(self.stage/path, artist='Band', albumartist='Band', album='Record',
                       title=f'Song {i}', tracknumber=number, date='2015', genre='Rock')
            if i in flagged:
                evidence.append(dict(path=path,review_reason='Choose the recording',
                    assessment=dict(candidates=[dict(status='verified',
                        details={'title':f'Alternate {i}', 'artist-credit-phrase':'Band'})])))
        issue = dict(import_name='Drop', album='Record', tracks=self.paths, status='needs_review')
        fp = mixie.review_fingerprint(issue)
        issue.update(source_fingerprint=fp, details=dict(kind='recording_review', tracks=evidence, source_fingerprint=fp))
        if resolved:
            issue['tag_edits'] = {'tracks':{self.paths[i-1]:{'title':f'Song {i}'} for i in resolved}}
        mixie.save_review_queue([issue])
        self.window.navigate('Review')

    def select(self, path):
        index = self.screen.track.findData(path)
        self.screen.track.setCurrentIndex(index)
        self.screen.track.activated.emit(index)

    def test_choice_skips_clear_and_saved_tracks_wraps_and_stops_on_last(self):
        self.open_album([1,2,3,4,5], flagged={1,3,4,5}, resolved={3})
        first, _, _, fourth, fifth = self.paths
        self.assertEqual(self.screen.current,first)
        self.select(fifth)
        self.screen.edited(None,'genre','Jazz')
        self.screen.save.click()
        self.assertEqual(self.screen.current,fifth)
        self.use.click()
        self.assertEqual(self.screen.current,first)
        self.screen.choices.setCurrentIndex(1)
        self.use.click()
        self.assertEqual(self.screen.current,fourth)
        self.use.click()
        self.assertEqual(self.screen.current,fourth)
        self.assertIn('No flagged tracks left',self.screen.status.text())
        self.assertTrue(self.screen.ready.isEnabled())
        self.assertFalse(self.screen.batch.isEnabled())
        issue, = mixie.load_review_queue()
        saved = issue['tag_edits']['tracks']
        self.assertEqual(saved[first]['title'],'Alternate 1')
        self.assertEqual(saved[fourth]['title'],'Song 4')
        self.assertEqual(saved[fifth]['title'],'Song 5')
        self.assertNotIn('apply_queue',issue)
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_failed_save_keeps_selection_and_retry_advances(self):
        self.open_album([1,2,3],flagged={1,3})
        first, _, third = self.paths
        self.screen.edited(None,'date','invalid date')
        self.screen.choices.setCurrentIndex(1)
        self.use.click()
        self.assertEqual(self.screen.current,first)
        self.assertEqual(self.screen.choices.currentIndex(),1)
        self.assertFalse(self.screen.options.isHidden())
        self.assertEqual(self.screen.flags(),[first,third])
        self.assertNotIn('tag_edits',mixie.load_review_queue()[0])
        self.screen.edited(None,'date','2016')
        self.assertEqual(self.screen.choices.currentIndex(),1)
        self.use.click()
        self.assertEqual(self.screen.current,third)
        issue, = mixie.load_review_queue()
        self.assertEqual(issue['manual_fields']['date'],'2016')
        self.assertEqual(issue['tag_edits']['tracks'][first]['title'],'Alternate 1')

    def test_last_recording_choice_moves_to_outstanding_number_conflict(self):
        self.open_album([1,2,2],flagged={1})
        self.use.click()
        self.assertEqual(self.screen.current,self.paths[1])
        self.assertIn('Shared track number',self.screen.reason.text())
        self.assertFalse(self.screen.ready.isEnabled())
