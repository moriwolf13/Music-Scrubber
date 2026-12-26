"""Regression cases from the Deck checkpoint. All media and providers are fixtures."""
from contextlib import redirect_stdout
from io import StringIO
import errno
import os
from pathlib import Path
import shutil
import zipfile
from unittest.mock import patch

import archive
import mixie
import mixie_config as config
import mixie_finalizer as final
import mixie_staging as stage
import mixie_workstation as desk
import sort
import tag
from support import WorkspaceCase, make_audio
import test_offline_staging as offline
import test_staged_completion as completion


class CurrentStaging(WorkspaceCase):
    def setUp(self):
        super().setUp()
        offline.enable_clean_layout(self)
        self.stack.enter_context(redirect_stdout(StringIO()))

    def stage_now(self):
        return sort.stage_for_ingest(organize=True)

    def test_both_empty_and_partial_deleted_album(self):
        drop = self.inbox/'Mixed download'
        for album, song in [('Cleared', 'Gone'), ('Present', 'One'), ('Present', 'Two')]:
            make_audio(drop/(song+'.flac'), artist='Band', album=album, title=song, tracknumber='1')
        self.stage_now()
        shutil.rmtree(drop)
        shutil.rmtree(self.stage/'Band - Cleared')
        (self.stage/'Band - Present/Two.flac').unlink()
        self.stage_now()
        current, = tag.group_staged_albums().values()
        self.assertEqual(('Present', ['One.flac']), (current['album'], [r['path'].name for r in current['tracks']]))
        shutil.rmtree(self.stage/'Band - Present')
        self.stage_now()
        self.stage_now()
        self.assertEqual({}, tag.group_staged_albums())
        self.assertEqual([], list(self.staged_albums()))

    def test_only_a_present_inbox_zip_can_bring_back_a_cleared_album(self):
        packed = self.inbox/'Purchase.zip'
        with zipfile.ZipFile(packed, 'w') as delivery:
            for album in ('Cleared', 'Present'):
                song = self.root/(album+'.flac')
                make_audio(song, artist='Band', album=album, title=album, tracknumber='1')
                delivery.write(song, 'music/'+song.name)
        self.stage_now()
        shutil.rmtree(self.stage/'Band - Cleared')
        self.stage_now()
        self.assertEqual({'Band - Present','Band - Cleared'}, {p.name for p in self.staged_albums()})
        packed.unlink()
        shutil.rmtree(self.stage/'Band - Cleared')
        self.stage_now()
        self.assertEqual({'Band - Present'}, {p.name for p in self.staged_albums()})

    def test_recover_an_interrupted_intake_from_the_renamed_staged_folder(self):
        path = self.stage/'Dropped folder'
        make_audio(path/'One.flac', artist='Band', album='Record', title='One', tracknumber='1')
        before = sort.file_manifest(path)
        with patch.object(sort, '_write_staging_provenance', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError,'interrupted'):
                self.stage_now()
        self.assertTrue(stage._location().with_name('stage-intake.json').exists())
        make_audio(path/'Second.flac', artist='Band', album='Later', title='Second', tracknumber='1')
        self.stage_now()
        self.assertTrue((self.stage/'Band - Later'/'Second.flac').is_file())
        self.assertEqual(before,sort.file_manifest(self.stage/'Band - Record'))
        self.assertFalse(stage._location().with_name('stage-intake.json').exists())

    def test_loose_and_nested_staging_inputs_group_by_tags_and_retry(self):
        make_audio(self.stage/'Loose.flac', artist='Band', album='Record', title='Loose', tracknumber='1')
        make_audio(self.stage/'Mess'/'Deep'/'Nested.flac', artist='Band', album='Record', title='Nested', tracknumber='2')
        self.stage_now()
        self.stage_now()
        folder, = self.staged_albums()
        self.assertEqual('Band - Record',folder.name)
        self.assertEqual({'Loose.flac','Nested.flac'}, {p.name for p in folder.iterdir()})
        self.assertEqual(2,len(stage.provenance(folder.name)['transactions']))


class Filenames(WorkspaceCase):
    def plan(self, style, rows):
        tracks = []
        for index, (number, title) in enumerate(rows):
            tracks.append(dict(path=self.track_path(f'Drop/{index}.flac'), track_number=number,
                               artist='Guest', album_artist='Band', album='Record', title=title))
        with patch.object(config,'load', return_value=dict(filename_format=style)):
            result = sort.plan_library_sort(tracks, approved=True)
        return [Path(row['destination']).name for row in result]

    def test_five_styles_use_track_credit_and_final_tags(self):
        self.assertEqual('title',config.defaults()['filename_format'])
        expected = dict(title='Intro', number_title='09 - Intro', album_title='Record - Intro',
                        artist_title='Guest - Intro', artist_album_number_title='Guest - Record - 09 - Intro')
        for key, stem in expected.items():
            self.assertEqual([stem+'.flac'], self.plan(key, [(9, 'Intro')]))

    def test_collision_suffixes_are_symmetric_and_require_distinct_slots(self):
        for order in ((2, 8), (8, 2)):
            self.assertEqual([f'Intro ({n:02d}).flac' for n in order],self.plan('title',[(n,'Intro') for n in order]))
        with self.assertRaisesRegex(ValueError,'needs review'):
            self.plan('title',[(2,'Intro'),(2,'Intro')])


class NativeControls(WorkspaceCase):
    filename_format = 'title'

    def test_filename_preview_and_review_backup_retry_controls(self):
        try:
            import gui.window as mixie_qt
            from PySide6.QtCore import QTimer
            from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLabel, QPushButton
        except ImportError:
            self.skipTest('Native Qt dependencies are unavailable.')
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        app = QApplication.instance() or QApplication([])
        window = mixie_qt.Window()
        self.addCleanup(window.close)

        # Run the normal modal settings handler while driving its actual controls.
        observations = []
        def exercise():
            dialog = app.activeModalWidget()
            try:
                combo, = [w for w in dialog.findChildren(QComboBox) if w.accessibleName() == 'Track filenames']
                observations.append((combo.currentData(),combo.count()))
                combo.setCurrentIndex(combo.findData('artist_album_number_title'))
                observations.append(any(w.text() == 'Caravan Palace - Panic - 09 - Dramophone.flac'
                                        for w in dialog.findChildren(QLabel)))
                save, = [w for w in dialog.findChildren(QPushButton) if w.text() == 'Save settings']
                save.click()
            finally:
                if isinstance(dialog, QDialog) and dialog.isVisible():
                    dialog.reject()
        for _ in range(2):
            QTimer.singleShot(0, exercise)
            window.settings()
        self.assertEqual([('title',5),True,('artist_album_number_title',5),True], observations)
        self.assertEqual('artist_album_number_title',config.load()['filename_format'])

        review = window.review
        item = dict(id='s',event_id='live',folder='Band - Streets',name='Streets',revision='one',backup=True,
                    ready=False,choices=0,tracks=['Band - Streets/song.flac'],reason='No space left on device')
        window.ingest.ingest_event(dict(type='album_start',album_id='live',album='Streets',tracks=[]))
        window.ingest.ingest_event(dict(type='album_result',album_id='live',status='archive_pending'))
        node = window.ingest.albums['live']
        self.assertEqual(window.colors['warning'].lower(),node.foreground(1).color().name())
        review.populate([item])
        self.assertFalse(review.retry_backup.isHidden())
        self.assertEqual('warning',review.empty.property('tone'))
        def worker(request, done, failed=None):
            if request['op'] == 'retry_backup':
                self.assertEqual(item,request['row'])
                self.assertFalse(review.meter.isHidden())
                done({'message':'Library and album backup verified.'})
            else:
                self.assertEqual('queue',request['op'])
                done([])
        with patch.object(window,'job',side_effect=worker):
            review.retry_backup.click()
        self.assertTrue(review.retry_backup.isHidden())
        self.assertEqual('Verified & archived', node.text(1))
        self.assertEqual(window.colors['success'].lower(),node.foreground(1).color().name())
        self.assertIn('Streets',review.status.text())


class DeckAlbums(completion.StagedFixture):
    filename_format = 'title'

    def album(self, album, artist, count, *, extra=False):
        titles = [f'Song {i:02d}' for i in range(1,count+1)]
        if extra:
            titles[8]='Dramophone'
        self.release('r', album, artist, titles)
        for i,title in enumerate(titles,1):
            path = self.song('Download',f'{i:02d} - {title}.flac',album,artist,title,f'r-{i}',f'{i}/{count}')
            if extra and i==9:
                shutil.copy2(path,path.with_name('Dramophone.flac'))
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Download')
        return self.stage/f'{artist} - {album}'

    def test_empty_run_ignores_previous_reviews_library_and_private_inputs(self):
        folder = self.album('Americana','The Offspring',2)
        shutil.rmtree(folder)
        make_audio(self.library/'Will Wood'/'The Normal Album'/'One.flac',title='One')
        mixie.save_review_queue([{'import_name':folder.name,'album':'Americana','tracks':[folder.name+'/Old.flac'],
                                  'status':'needs_review','tag_edits':{'album':{'genre':'Saved'}}}])
        answers = []
        for directory, suffix in [('review-answers','-cover'),('review-answers','-hold'),
                                  ('cue-confirmations',''),('purchase-choices','')]:
            folder = self.script/'.mixie_state'/directory
            folder.mkdir(parents=True,exist_ok=True)
            answer = folder/('a'*64+suffix+'.json')
            answer.write_text('{}')
            answers.append(answer)
        personal = folder/'my-notes.txt'
        personal.write_text('Keep')
        music = sort.file_manifest(self.library)
        with patch.object(mixie,'preview_album',side_effect=AssertionError('absent album nominated')):
            self.ingest()
            self.ingest()
        self.assertEqual([],mixie.load_review_queue())
        self.assertEqual([],list(self.staged_albums()))
        self.assertEqual(music,sort.file_manifest(self.library))
        self.assertFalse(any(p.exists() for p in answers))
        self.assertEqual('Keep',personal.read_text())

    def test_panic_reaches_scanning_and_verifies_all_14(self):
        folder = self.album('Panic','Caravan Palace',14,extra=True)
        (folder/'Dramophone.flac').unlink()
        mixie.save_review_queue([dict(import_name=folder.name, album='Panic',tracks=[folder.name+'/Dramophone.flac'],
                                      status='needs_review',tag_edits={'album':{'genre':'Stale'}})])
        self.ingest()
        dest = self.library/'Caravan Palace'/'Panic'
        self.assertEqual(14,len(list(dest.glob('*.flac'))),self.log.getvalue())
        self.assertTrue((dest/'Dramophone.flac').is_file())
        self.assertEqual([],mixie.load_review_queue())
        self.assertFalse(folder.exists())

    def test_replacement_inbox_folder_and_earlier_staged_album_both_complete(self):
        self.release('old','First','Band',['First song'])
        self.song('Purchase','first.flac','First','Band','First song','old-1','1/1')
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Purchase')
        self.release('new','Second','Band',['Second song'])
        self.song('Purchase','second.flac','Second','Band','Second song','new-1','1/1')
        self.ingest()
        self.assertEqual({'First/First song.flac','Second/Second song.flac'},
                         {p.relative_to(self.library/'Band').as_posix() for p in self.library.rglob('*.flac')},
                         self.log.getvalue())
        self.assertEqual([],list(self.stage.iterdir()))
        self.assertEqual([],mixie.load_review_queue())
        for row in final._state()['finalized'].values():
            final._validate_archives(row)

    def test_streets_of_gold_retries_only_album_backup(self):
        self.album('Streets of Gold','3OH!3',16)
        with patch.object(final,'_write_zip', side_effect=OSError(errno.ENOSPC,'No space left on device')):
            self.ingest()
        issue, = mixie.load_review_queue()
        self.assertTrue(mixie._archive_pending(issue), self.log.getvalue())
        files = sort.file_manifest(self.library)
        self.assertEqual(16,sum(n.endswith('.flac') for n in files))
        with patch.object(archive,'create_verified_zip',side_effect=AssertionError('whole-library ZIP')), \
             patch.object(mixie,'test_review_decision',side_effect=AssertionError('unexpected re-import')), \
             patch.object(mixie,'preview_album',side_effect=AssertionError('unexpected new scan')):
            import mixie_native_worker as worker
            with patch.object(desk,'ROOT',self.script):
                selected, = worker.execute({'op':'queue'})
                self.assertTrue(selected['backup'])
                self.assertFalse(selected['ready'])
                message = worker.execute(dict(op='retry_backup', row=selected))['message']
                self.assertEqual([],worker.execute({'op':'queue'}))
        self.assertIn('verified',message)
        self.assertEqual(files,sort.file_manifest(self.library))
        self.assertEqual([],mixie.load_review_queue())
        row, = final._state()['finalized'].values()
        self.assertEqual('Streets of Gold.zip', Path(row['library']['path']).name)
        final._validate_archives(row)
