"""Explicit Apply All membership, restart, and native batch verification."""
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from mutagen import File
from mutagen.flac import FLAC, Picture

import mixie
import mixie_finalizer as final
import mixie_native_worker as worker
import reviewing.session as session
import reviewing.decisions as ui
import mixie_workstation as desk
import sort
import tag
import test_staged_completion as staged


class ReviewBatch(staged.StagedFixture):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(desk, 'ROOT', self.script))

    def seed(self, *names, keep_inbox=False, deliveries=None):
        for index, name in enumerate(names):
            purchase = (deliveries or {}).get(name, 'Purchase '+name)
            track = self.song(purchase, name+'.flac', name, 'Band', name+' song', str(index))
            media = FLAC(track)
            media['date'] = ['2015']
            cover = Picture()
            cover.type, cover.mime, cover.data = 3, self.cover['mime'], self.cover['data']
            media.add_picture(cover)
            media.save()
        sort.stage_for_ingest(organize=True)
        if not keep_inbox:
            for source in self.inbox.iterdir():
                shutil.rmtree(source)
        albums = {a['album']: mixie._album_issue(a) for a in tag.group_staged_albums().values()}
        mixie.save_review_queue([dict(albums[n], status='needs_review', reason='Review proposed tags') for n in names])

    def row(self, name):
        return next(row for row in worker.queue() if row['name']==name)

    def mark(self, row):
        model = worker.execute(dict(op='view', row=row))
        return worker.execute(dict(op='ready', row=row, value=model['source_fingerprint']))

    def test_mark_and_list_do_no_media_or_library_work_and_drafts_stay_out(self):
        self.seed('Reviewed','Draft')
        row = self.row('Reviewed')
        model = worker.execute(dict(op='view', row=row))
        worker.execute(dict(op='save',row=self.row('Draft'),value=[[None,'genre','Industrial']]))
        with patch.object(mixie,'review_fingerprint',side_effect=AssertionError('reread media')), \
             patch.object(ui,'prepare_approval',side_effect=AssertionError('prepared an import')), \
             patch.object(desk,'destination_state',side_effect=AssertionError('scanned library')):
            worker.execute(dict(op='ready',row=row,value=model['source_fingerprint']))
            reviewed = self.row('Reviewed')
            self.assertTrue(reviewed['ready'])
            self.assertFalse(self.row('Draft')['ready'])
            worker.execute(dict(op='unready',row=reviewed))
            self.assertFalse(self.row('Reviewed')['ready'])
            with self.assertRaisesRegex(ValueError,'another window'):
                worker.execute(dict(op='batch_apply',row=reviewed))
            with self.assertRaisesRegex(ValueError,'no longer marked'):
                worker.execute(dict(op='batch_apply',row=self.row('Draft')))
        self.assertFalse(list(self.library.rglob('*.flac')))
        self.assertFalse(list(self.backup.rglob('*.zip')))
        self.assertNotIn('source_fingerprint',mixie.load_review_queue()[0])

    def test_saved_edits_disarm_queue_and_new_ingest_clears_marks(self):
        self.seed('First')
        self.mark(self.row('First'))
        selected = self.row('First')
        worker.execute(dict(op='save',row=selected,value=[[None,'genre','Jazz']]))
        self.assertFalse(self.row('First')['ready'])
        with self.assertRaisesRegex(ValueError,'another window'):
            worker.execute(dict(op='batch_apply',row=selected))
        self.mark(self.row('First'))
        self.assertTrue(self.row('First')['ready'])
        with mixie.ingest_session():
            session.current_choices(mixie)
        self.assertEqual(worker.queue(),[])

    def test_mark_requires_flagged_recording_and_release_mapping(self):
        self.seed('One')
        issue, = mixie.load_review_queue()
        track, = issue['tracks']
        fp = mixie.review_fingerprint(issue)
        issue['details'] = dict(tracks=[dict(path=track,review_reason='Live or studio?')])
        mixie.save_review_queue([issue])
        with self.assertRaisesRegex(ValueError,'recording choice'):
            worker.execute(dict(op='ready', row=self.row('One'), value=fp))
        issue['chosen_edition'] = 'chosen'
        issue['interpretation'] = dict(status='draft',tracks={})
        mixie.save_review_queue([issue])
        self.assertEqual(1,self.row('One')['choices'])
        with self.assertRaisesRegex(ValueError,'recording choice'):
            worker.execute(dict(op='ready', row=self.row('One'), value=fp))
        self.assertFalse(self.row('One')['ready'])

    def test_existing_explicit_approval_survives_update_and_removal(self):
        self.seed('Old')
        issue, = mixie.load_review_queue()
        decision, _ = ui.prepare_approval(mixie, issue, interactive_preview=True)
        issue['interpretation'] = decision
        self.assertTrue(ui._finish(mixie,issue,[issue]))
        self.assertTrue(self.row('Old')['ready'])
        worker.execute(dict(op='unready',row=self.row('Old')))
        self.assertFalse(self.row('Old')['ready'])
        saved, = mixie.load_review_queue()
        self.assertEqual(saved['interpretation'],decision)
        refreshed = {k:v for k,v in saved.items() if k!='apply_queue'}
        rebuilt, = mixie.reconcile_review_queue([refreshed])
        self.assertFalse(desk.apply_queue_state(rebuilt)[0])

    def test_retained_library_tags_require_individual_confirmation(self):
        self.seed('Overlap')
        self.mark(self.row('Overlap'))
        with patch.object(desk,'check_destinations',return_value=['Overlap song']), \
             patch.object(mixie,'finalize_reviewed_album',side_effect=AssertionError('committed conflict')):
            with self.assertRaisesRegex(ValueError,'Existing library tags'):
                worker.execute(dict(op='batch_apply',row=self.row('Overlap')))
        self.assertFalse(self.row('Overlap')['ready'])
        self.assertIn('Apply this album',self.row('Overlap')['blocked'])

    def test_failed_backup_returns_to_backup_retry_without_reimport(self):
        self.seed('Backups', keep_inbox=True)
        self.mark(self.row('Backups'))
        with patch.object(final, '_write_zip', side_effect=OSError('Simulated disk full')):
            with self.assertRaisesRegex(ValueError,'pending'):
                worker.execute(dict(op='batch_apply',row=self.row('Backups')))
        pending = self.row('Backups')
        self.assertTrue(pending['backup'])
        self.assertTrue((self.inbox/'Purchase Backups/Backups.flac').is_file())
        self.assertTrue((self.stage/pending['tracks'][0]).is_file())
        self.assertFalse(pending['ready'])
        library = sort.file_manifest(self.library)
        self.assertTrue(library)
        with patch.object(mixie,'test_review_decision',side_effect=AssertionError('reimported')):
            worker.execute(dict(op='retry_backup',row=pending))
        self.assertEqual(sort.file_manifest(self.library),library)
        self.assertEqual(worker.queue(),[])
        self.assertFalse(list(self.stage.iterdir()))
        self.assertFalse(list(self.inbox.iterdir()))
        archived, = final._state()['finalized'].values()
        final._validate_archives(archived)

    def confirm(self, name):
        row = self.row(name)
        preview = worker.execute(dict(op='preview', row=row))
        return worker.execute(dict(op='confirm', row=row, token=preview['token']))

    def test_confirm_clears_only_owned_inputs_and_preserves_new_inbox_delivery(self):
        self.seed('Verified','Unreviewed',keep_inbox=True)
        saved = self.row('Verified')
        self.mark(saved)
        self.assertTrue((self.stage/saved['tracks'][0]).is_file())
        self.assertTrue((self.inbox/'Purchase Verified/Verified.flac').is_file())
        unrelated = self.inbox/'New loose.flac'
        unrelated.write_bytes(b'a later drop')
        result = self.confirm('Verified')
        self.assertIn('cleared from staging',result['message'])
        self.assertFalse((self.stage/saved['folder']).exists())
        self.assertFalse((self.inbox/'Purchase Verified').exists())
        self.assertTrue((self.library/'Band/Verified').is_dir())
        self.assertTrue((self.inbox/'Purchase Unreviewed/Unreviewed.flac').is_file())
        self.assertTrue((self.stage/self.row('Unreviewed')['tracks'][0]).is_file())
        self.assertEqual(unrelated.read_bytes(),b'a later drop')
        saved_album, = final._state()['finalized'].values()
        final._validate_archives(saved_album)

    def test_shared_download_held_for_sibling_then_retired_by_batch(self):
        self.seed('First','Last',keep_inbox=True,deliveries={'First':'Artist discography','Last':'Artist discography'})
        first, last = self.row('First'), self.row('Last')
        physical = self.inbox/'Artist discography'
        original = sort.file_manifest(physical)
        result = self.confirm('First')
        self.assertIn('Shared download retained',result['message'])
        self.assertFalse((self.stage/first['folder']).exists())
        self.assertEqual(original,sort.file_manifest(physical))
        self.assertTrue((self.stage/last['tracks'][0]).is_file())
        sort.stage_for_ingest(organize=True)
        self.assertFalse((self.stage/first['folder']).exists())
        self.mark(self.row('Last'))
        worker.execute(dict(op='batch_apply',row=self.row('Last')))
        self.assertEqual(worker.queue(),[])
        self.assertFalse(list(self.inbox.iterdir()))
        self.assertFalse(list(self.stage.iterdir()))
        self.assertEqual(2,len(final._state()['finalized']))
        for row in final._state()['finalized'].values():
            final._validate_archives(row)

    def test_finish_verified_retires_prior_applies_and_keeps_other_review_drafts(self):
        self.seed('Previously applied','Still reviewing',keep_inbox=True)
        old_apply = mixie.finalize_reviewed_album
        def previous_behavior(*args, **kwargs):
            return old_apply(*args, **{**kwargs, 'allow_source_cleanup':False})
        completed = self.row('Previously applied')
        with patch.object(mixie,'finalize_reviewed_album',side_effect=previous_behavior):
            self.confirm(completed['name'])
        self.assertTrue((self.stage/completed['folder']).is_dir())
        self.assertTrue((self.inbox/'Purchase Previously applied').is_dir())
        worker.execute(dict(op='save',row=self.row('Still reviewing'),value=[[None,'genre','Synthpop']]))
        self.mark(self.row('Still reviewing'))
        draft, = mixie.load_review_queue()
        library = sort.file_manifest(self.library)
        with patch.object(mixie,'test_review_decision',side_effect=AssertionError('reimported')), \
             patch.object(mixie,'preview_album',side_effect=AssertionError('rescanned')), \
             patch.object(sort,'sort_inbox',side_effect=AssertionError('restaged')):
            self.assertEqual(mixie.finalize_verified_imports(allow_source_cleanup=True),(0,[]))
            self.assertEqual(mixie.finalize_verified_imports(allow_source_cleanup=True),(0,[]))
        self.assertEqual(sort.file_manifest(self.library),library)
        self.assertFalse((self.stage/completed['folder']).exists())
        self.assertFalse((self.inbox/'Purchase Previously applied').exists())
        pending, = mixie.load_review_queue()
        self.assertEqual(pending['tag_edits'],draft['tag_edits'])
        self.assertEqual(pending['apply_queue'],draft['apply_queue'])
        self.assertTrue((self.inbox/'Purchase Still reviewing').is_dir())
        self.assertTrue((self.stage/pending['tracks'][0]).is_file())

    def test_cleanup_failure_stays_visible_and_retries_without_another_import(self):
        self.seed('Busy',keep_inbox=True)
        self.mark(self.row('Busy'))
        with patch.object(final,'_cleanup_sources',side_effect=PermissionError('Inbox is read only')):
            with self.assertRaisesRegex(ValueError,'Source cleanup pending.*Inbox is read only'):
                worker.execute(dict(op='batch_apply',row=self.row('Busy')))
            blocked = self.row('Busy')
            self.assertTrue(blocked['backup'] and blocked['cleanup'])
            _, problems = mixie.finalize_verified_imports(allow_source_cleanup=True)
            self.assertTrue(problems)
            self.assertTrue(self.row('Busy')['cleanup'])
        self.assertTrue((self.stage/blocked['tracks'][0]).is_file())
        self.assertTrue((self.inbox/'Purchase Busy/Busy.flac').is_file())
        with patch.object(mixie,'test_review_decision',side_effect=AssertionError('reimported')):
            worker.execute(dict(op='retry_backup',row=self.row('Busy')))
        self.assertEqual(worker.queue(),[])
        self.assertFalse(list(self.inbox.iterdir()))
        self.assertFalse(list(self.stage.iterdir()))

    def test_retry_after_retirement_and_interrupted_queue_save_requires_exact_receipt(self):
        self.seed('Restart',keep_inbox=True)
        self.mark(self.row('Restart'))
        with patch.object(final,'_cleanup_sources',side_effect=OSError('Deferred')):
            with self.assertRaisesRegex(ValueError,'Source cleanup pending'):
                worker.execute(dict(op='batch_apply',row=self.row('Restart')))
        pending, = mixie.load_review_queue()
        with mixie.ingest_session():
            count, problems = final.finish_verified_albums(mixie,mixie._queued_album_claims([pending]),
                                                          allow_source_cleanup=True,selected_only=True)
        self.assertEqual((count,problems),(0,[]))
        self.assertFalse(list(self.stage.iterdir()))
        pin = pending['source_fingerprint']
        pending['source_fingerprint'] = '0'*64
        mixie.save_review_queue([pending])
        with patch.object(mixie,'test_review_decision',side_effect=AssertionError('reimported')):
            with self.assertRaisesRegex(ValueError,'Rescan'):
                worker.execute(dict(op='retry_backup',row=self.row('Restart')))
            pending['source_fingerprint'] = pin
            mixie.save_review_queue([pending])
            worker.execute(dict(op='retry_backup',row=self.row('Restart')))
        self.assertEqual(worker.queue(),[])
        self.assertFalse(list(self.inbox.iterdir()))

    def test_changed_inbox_after_review_is_retained_with_its_stage(self):
        self.seed('Changed',keep_inbox=True)
        row = self.row('Changed')
        self.mark(row)
        changed = self.inbox/'Purchase Changed/Changed.flac'
        changed.write_bytes(b'new bytes at the old path')
        with self.assertRaisesRegex(ValueError,'pending'):
            worker.execute(dict(op='batch_apply',row=self.row('Changed')))
        self.assertEqual(changed.read_bytes(),b'new bytes at the old path')
        self.assertTrue((self.stage/row['tracks'][0]).is_file())
        self.assertEqual([r['name'] for r in worker.queue()],['Changed'])
        self.assertFalse(final._state()['completed'])

    def test_native_next_undo_restart_and_batch_with_changed_middle_album(self):
        try:
            from PySide6.QtWidgets import QApplication
            import gui.window as mixie_qt
        except ImportError:
            self.skipTest('Native Qt dependencies are unavailable.')
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        app = QApplication.instance() or QApplication([])
        self.seed('First','Held','Last','Draft')
        ops = []
        def drive(request, done, failed=None):
            ops.append((request['op'],(request.get('row') or {}).get('name')))
            try:
                result = worker.execute(request)
            except (ValueError, RuntimeError, OSError) as error:
                if not failed:
                    raise
                failed(str(error))
            else:
                done(result)
        def open_window():
            window = mixie_qt.Window()
            self.addCleanup(window.close)
            self.stack.enter_context(patch.object(window, 'job', side_effect=drive))
            window.navigate('Review')
            return window.review
        screen = open_window()
        self.assertEqual(screen.row['name'],'First')
        screen.edited(None,'genre','Synthpop')
        screen.ready.click()
        self.assertEqual(screen.row['name'],'Held')
        self.assertEqual('Apply All (1)',screen.batch.text())
        screen.scope.setCurrentIndex(1)
        screen.scope.activated.emit(1)
        self.assertIn('✓ Reviewed',screen.picker.currentText())
        screen.ready.click()
        self.assertEqual((screen.row['name'],screen.scope.currentIndex()),('First',0))
        self.assertEqual(screen.value(None,'genre'),'Synthpop')
        screen.ready.click()
        screen.ready.click()
        screen.ready.click()
        self.assertEqual(screen.row['name'],'Draft')
        screen.edited(None,'genre','Jazz')
        screen.save.click()
        self.assertEqual('Apply All (3)',screen.batch.text())
        self.assertFalse(any(op in ('preview','confirm','batch_apply') for op,_ in ops))
        self.assertFalse(list(self.library.rglob('*.flac')))
        screen.window().close()
        screen = open_window()
        self.assertEqual(screen.row['name'],'Draft')
        self.assertEqual(screen.scope.itemText(1),'Apply All queue (3)')
        held_file = self.stage/self.row('Held')['tracks'][0]
        media = File(held_file, easy=True)
        media['date'] = ['2001']
        media.save()
        screen.batch.click()
        self.assertIn('Confirm',screen.batch.text())
        self.assertFalse(list(self.library.rglob('*.flac')))
        screen.batch.click()
        app.processEvents()
        self.assertEqual([n for op,n in ops if op=='batch_apply'],['First','Held','Last'])
        self.assertIn('2 verified · 1 needs attention',screen.status.text())
        self.assertIn('Held',screen.last_problems[0])
        self.assertFalse(screen.batch_busy)
        self.assertEqual([(r['name'], r['ready']) for r in worker.queue()], [('Held',False),('Draft',False)])
        self.assertIn('changed',self.row('Held')['blocked'].lower())
        self.assertTrue(held_file.exists())
        library = list(self.library.rglob('*.flac'))
        self.assertEqual({p.parent.name for p in library},{'First','Last'},self.log.getvalue())
        first = next(p for p in library if p.parent.name=='First')
        self.assertEqual(File(first,easy=True)['genre'],['Synthpop'])
        backups = list(final._state()['finalized'].values())
        self.assertEqual(len(backups),2)
        for album in backups:
            final._validate_archives(album)
            self.assertEqual(album['library_hashes'], sort.file_manifest(Path(album['library_root'])))
