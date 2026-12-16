"""Full-library retests, interruption recovery and measured archive progress."""
from contextlib import ExitStack
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import archive
import mixie
import mixie_events
import mixie_full_retest as full
import mixie_progress as progress
import mixie_retest as rt
import mixie_retest_report as report
import sort


class FullLibraryRetest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))/'Scrubber'
        root.mkdir()
        self.root = root
        self.library = root.parent/'Music Library'
        self.inbox,self.stage = root/'Inbox',root/'.staging'
        for path in (self.library,self.inbox,self.stage,root/'.backups'):
            path.mkdir()
        for name,path in {'ROOT':root,'BACKUP':root/'.backups','MARKER':root/'marker.json','SESSIONS':root/'sessions'}.items():
            stack.enter_context(patch.object(rt,name,path))
        for name,path in {'inbox_folder':self.inbox,'staging_folder':self.stage,'music_library_folder':self.library,'script_folder':root}.items():
            stack.enter_context(patch.object(sort,name,str(path)))
        stack.enter_context(patch.object(archive,'backup_folder',str(rt.BACKUP)))
        stack.enter_context(patch.object(mixie,'_prepare_artist_archives'))
        nested = self.library/'artist'/'album'
        nested.mkdir(parents=True)
        (nested/'t.flac').write_bytes(b'audio')
        (nested/'cover.jpg').write_bytes(b'art')
        (self.library/'liner notes.txt').write_bytes(b'notes')
        (self.library/'empty folder').mkdir()
        (self.inbox/'pending.zip').write_bytes(b'queued')
        (self.stage/'pending folder').mkdir()
        (self.stage/'pending folder'/'track.flac').write_bytes(b'pending music')
        (root/'.needs_review.json').write_text('{"version":1,"issues":[]}')
        self.inventory = sort.file_manifest(self.library)

    def previous_is_back(self):
        self.assertEqual(sort.file_manifest(self.library),self.inventory)
        self.assertEqual((self.inbox/'pending.zip').read_bytes(),b'queued')
        self.assertEqual((self.stage/'pending folder'/'track.flac').read_bytes(),b'pending music')
        self.assertTrue((self.root/'.needs_review.json').is_file())
        self.assertFalse(rt.MARKER.exists())

    def empty_work(self):
        (self.inbox/'pending.zip').unlink()
        (self.stage/'pending folder'/'track.flac').unlink()

    def test_copy_uses_only_album_zips_and_leaves_library_in_place(self):
        self.empty_work()
        r = full.prepare()
        self.assertEqual(sort.file_manifest(self.inbox), self.inventory)
        self.assertEqual(sort.file_manifest(self.library), self.inventory)
        self.assertTrue((self.inbox/'empty folder').is_dir())
        self.assertTrue(r['library_only'])
        self.assertNotIn('snapshot', r)
        self.assertTrue(all(path.suffix == '.json' for path in rt.SESSIONS.rglob('*') if path.is_file()))
        self.assertEqual(len(list(rt.BACKUP.rglob('*.zip'))), 2)
        self.assertIn('t.flac', sort.zip_manifest(rt.BACKUP/'Library/artist/album.zip'))
        self.assertIn('liner notes.txt', sort.zip_manifest(rt.BACKUP/'Library/.mixie-loose/Library files.zip'))
        with self.assertRaisesRegex(RuntimeError, 'kept the library'):
            full.restore()

    def test_siblings_are_separate_drops_but_reconcile_with_their_original_paths(self):
        import types
        self.empty_work()
        second = self.library/'artist'/'other'/'Disc 1'
        second.mkdir(parents=True)
        (second/'t.flac').write_bytes(b'second album')
        original = sort.file_manifest(self.library)
        session = full.prepare()['session']
        deliveries = report.deliveries(session)
        for name in ('artist - album', 'artist - other'):
            self.assertEqual(deliveries[name], sort.file_manifest(self.inbox/name))
        self.assertIn('Disc 1/t.flac', deliveries['artist - other'])
        self.assertEqual(original, sort.file_manifest(self.library))
        token = 'f'*32
        full.bind(dict(state='committed', source_kind='directory', source_name='artist - other',
                       import_name='physical', transaction_id=token, payload_hashes=deliveries['artist - other']))
        plan = dict(tracks={'t.flac':['physical/Disc 1/t.flac']}, transactions={'physical':token})
        service = types.SimpleNamespace(load_review_queue=lambda:[dict(import_name='organized',
                                        tracks=['organized/t.flac'])], _verified_imports=lambda:{})
        with patch.object(report.staging, 'records', return_value={'organized':plan}):
            result = report.report(service)
        self.assertEqual('Needs review', result['tracks']['artist/other/Disc 1/t.flac'])

    def test_never_parks_pending_work(self):
        with self.assertRaisesRegex(RuntimeError, 'pending work'):
            full.prepare()
        self.previous_is_back()
        self.assertFalse(rt.SESSIONS.exists())
        (self.inbox/'pending.zip').unlink()
        with self.assertRaisesRegex(RuntimeError, 'pending work'):
            full.prepare()

    def test_copy_failure_never_switches_live_music_or_leaves_an_interrupted_reset(self):
        self.empty_work()
        with patch.object(progress, 'copy_stream', side_effect=OSError('disk full')), self.assertRaises(OSError):
            full.prepare()
        self.assertEqual(sort.file_manifest(self.library), self.inventory)
        self.assertFalse(any(self.inbox.iterdir()))
        self.assertFalse(rt.MARKER.exists())
        self.assertFalse(list(self.root.glob('.mixie-incoming-*')))

    def test_reports_review_missing_output_and_unaccounted_input_separately(self):
        import types
        self.empty_work()
        (self.library/'artist/album/other.flac').write_bytes(b'another song')
        (self.library/'loose.aac').write_bytes(b'unsupported audio')
        r=full.prepare()
        payload=report.deliveries(r['session'])['artist']
        token='e'*32
        full.bind(dict(state='committed',source_kind='directory',source_name='artist',
                       import_name='physical',transaction_id=token,payload_hashes=payload))
        outputs={'one.flac':['physical/album/t.flac'],'two.flac':['physical/album/other.flac']}
        plan=dict(tracks=outputs,origins={k:v[0] for k,v in outputs.items()},transactions={'physical':token})
        unverified=self.library/'missing.flac'
        entry=dict(source_manifest=dict(import_name='organized',provenance=plan),
                   input_map={'organized/one.flac':dict(destination=str(unverified),
                   source_sha256=payload['album/t.flac'],destination_sha256='f'*64)},receipt={})
        service=types.SimpleNamespace(load_review_queue=lambda:[dict(import_name='organized',tracks=['organized/two.flac'])],
                                      _verified_imports=lambda:{'receipt':entry})
        with patch.object(report.staging,'records',return_value={'organized':plan}):
            result=report.report(service)
        self.assertEqual(result['tracks'],{'artist/album/t.flac':'Failed verification',
                         'artist/album/other.flac':'Needs review','loose.aac':'Unaccounted'})
        self.assertEqual(sum(result['counts'].values()),3)
        self.assertIn('liner notes.txt',result['archived_assets'])

    def test_missing_receipt_shows_unique_presence_without_claiming_an_import(self):
        import types
        self.empty_work()
        full.prepare()
        service = types.SimpleNamespace(load_review_queue=lambda: [], _verified_imports=lambda: {})
        result = report.report(service)
        self.assertEqual(result['tracks']['artist/album/t.flac'], 'Present without receipt')
        self.assertEqual(result['counts']['Imported'], 0)
        original = self.library / 'artist/album/t.flac'
        original.with_name('second.flac').write_bytes(original.read_bytes())
        result = report.report(service)
        self.assertEqual(result['tracks']['artist/album/t.flac'], 'Ambiguous destination')

    def test_measures_actual_bytes_inside_one_file(self):
        f=self.library/'large.bin'
        f.write_bytes(b'x'*(3*1024*1024+19))
        events=[]
        with mixie_events.observe(events.append), progress.task('Album','Album backup'), patch.object(progress,'monotonic',side_effect=range(1000)):
            sort.file_checksum(f)
        counted=[e for e in events if e['type']=='backup_progress']
        self.assertTrue(any(0<e['bytes_done']<f.stat().st_size and e['files_done']==0 for e in counted))
        self.assertEqual((counted[-1]['files_done'],counted[-1]['bytes_done']),(1,f.stat().st_size))



class NativeProgress(unittest.TestCase):
    def test_repeated_album_snapshot_preserves_track_and_archive_has_its_own_meter(self):
        try:
            from PySide6.QtWidgets import QApplication
            import gui.window as mixie_qt
        except ImportError:
            self.skipTest('Native Qt dependencies are unavailable.')
        with patch.dict(os.environ, {'QT_QPA_PLATFORM':'offscreen'}):
            app = QApplication.instance() or QApplication([])
            window = mixie_qt.Window()
            self.addCleanup(window.close)
            screen = window.ingest
            snapshot = dict(type='album_start',album_id='want',album='WANT (Deluxe)',
                            tracks=[dict(id='t',filename='01.flac')],track_count=1)
            screen.ingest_event(dict(type='run_workload',total=1))
            screen.ingest_event(snapshot)
            screen.ingest_event(dict(type='track_status',id='t',state='scanning',index=1,total=1))
            track=screen.tracks['t']
            screen.ingest_event(snapshot)
            self.assertIs(screen.tracks['t'],track)
            self.assertEqual(track.text(1),'Scanning')
            screen.ingest_event(dict(type='album_result',album_id='want',status='already_imported'))
            self.assertEqual(track.text(1),'Previously verified')
            self.assertEqual(track.foreground(1).color().name(),window.colors['success'].lower())
            screen.ingest_event(dict(type='backup_album',album='Reframe',scope='Album backup'))
            self.assertEqual(screen.album.text(),'Reframe')
            rv=window.review
            rv.verify_event(dict(type='backup_start',review=True,album='Into The Wild Life',tracks=15))
            rv.verify_event(dict(type='stage',label='Verifying library backup'))
            rv.verify_event(dict(type='backup_progress',scope='Full Music Library backup',phase='Reading back ZIP',
                                 files_done=1,files_total=6,bytes_done=2048,bytes_total=8192,filename='03.flac'))
            self.assertIn('15/15',rv.progress.text())
            self.assertEqual(rv.meter.value(),15)
            self.assertEqual(rv.backup.bar.value(),250)
            self.assertIn('03.flac',rv.backup.detail.text())
            self.assertIn('1/6 files',rv.backup.detail.text())
            app.processEvents()
