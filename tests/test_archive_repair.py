"""Deck archive cutover, preservation, recovery and public ingest reporting."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json
import shutil
from unittest.mock import patch
import warnings
import zipfile

from support import WorkspaceCase
import legacy_archive as archive
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_legacy_snapshots as snapshots
import sort
import test_selective_finalization as fixtures


import archive_history


class ArchiveRepairTests(archive_history.SharedDeliveryHistory):
    delivery = fixtures.SelectiveFinalizationTests.delivery

    def setUp(self):
        super().setUp()
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def repair(self, *options):
        # Explicitly build the former v2 layout for legacy rollback tests.
        # New installs must never perform this migration during startup.
        try:
            if not layout.active(self.backup) or (layout.state(self.backup)/layout.PENDING).exists():
                try:
                    layout.activate(self.backup)
                except layout.PendingLegacyPurchase:
                    final.finish_verified_albums(mixie, self.albums)
                    layout.activate(self.backup)
            if (self.backup/layout.LEDGER).exists():
                layout.retire(self.backup)
            if any(snapshots._kind(p.name, preserve_other=bool(options)) for p in self.backup.iterdir()):
                snapshots.relocate(self.backup, Path(options[1]) if options else None,
                                   archived=not options, preserve_other=bool(options))
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as error:
            raise SystemExit(str(error)) from None
        output = StringIO()
        with (patch.object(mixie.sys, 'argv', ['mixie.py', '--repair-archives', *options]),
              redirect_stdout(output)):
            mixie.main()
        return output.getvalue()

    def legacy(self, *, name='Package', zipped=False, loose=False, cleanup=True, matching_audio=False):
        names = (name+' First', name+' Second')
        self.delivery(album_names=names, verified=names, zipped=zipped, delivery_name=name,
                      matching_audio=matching_audio)
        if loose:
            archive.backup_staged_import(next(iter(self.albums.values())))
        self.assertEqual((2, []), final.finish_verified_albums(mixie, self.albums, allow_source_cleanup=cleanup))
        return names

    def test_real_deck_counts_restore_and_repeat_after_all_inputs_purged(self):
        originals, library = {}, {}
        for index in range(8):
            name = f'Store {index}'
            albums = self.legacy(name=name, zipped=index%2==0, loose=index<4)
            originals[name] = self.original_zip or self.original_files
            for album in albums:
                directory = self.library/'Synthetic Artist'/album
                library[album] = {str(p.relative_to(directory)): p.read_bytes() for p in directory.iterdir()}
        before = layout.visible_tree(self.backup)
        self.assertEqual({'Library':16,'Originals':0}, before['visible_zips'])
        self.assertEqual(49, len(before['nonconforming_files']))
        self.assertEqual({}, sort.file_manifest(self.inbox))
        self.assertEqual({}, sort.file_manifest(self.stage))
        old = sort.file_manifest(self.backup)
        text = self.repair()
        self.assertIn('8 Originals, 16 Library', text)
        self.assertIn('Verified 24 ZIP inventories', text)
        after = layout.audit(self.backup, deep=True)
        self.assertEqual([], after['unbound_zips'])
        self.assertEqual([], after['nonconforming_files'])
        self.assertEqual([], after['unexpected_directories'])
        for name, original in originals.items():
            path, = (self.backup/'Originals'/'Synthetic Artist').glob(name+'--*.zip')
            with zipfile.ZipFile(path) as z:
                if isinstance(original, bytes):
                    self.assertEqual(original, z.read('original.zip'))
                else:
                    self.assertEqual(original, {k[6:]:z.read(k) for k in z.namelist() if k.startswith('files/')})
        for album, members in library.items():
            with zipfile.ZipFile(self.backup/'Library'/'Synthetic Artist'/(album+'.zip')) as z:
                self.assertEqual(members, {k:z.read(k) for k in z.namelist() if k != final.MANIFEST_NAME})
        before_repeat = {p:(p.stat().st_mtime_ns, sort.file_checksum(p)) for p in self.backup.rglob('*.zip')}
        self.repair()
        self.assertEqual(before_repeat, {p:(p.stat().st_mtime_ns, sort.file_checksum(p)) for p in self.backup.rglob('*.zip')})
        snapshots.relocate(self.backup, restore=True)
        layout.rollback(self.backup)
        restored = sort.file_manifest(self.backup)
        self.assertTrue(all(restored.get(path)==digest for path,digest in old.items()))

    def test_closed_receipt_without_matching_recordings_keeps_the_download(self):
        from backups import retirement
        self.legacy(name='Different', loose=True)
        self.repair()
        before = sort.file_manifest(self.backup)
        with redirect_stdout(StringIO()) as out:
            retirement.retire()
        self.assertIn('No verified copy', out.getvalue())
        self.assertNotIn('--discard-history', out.getvalue())
        self.assertEqual(before, sort.file_manifest(self.backup))

    def test_retire_closed_deliveries_preserves_active_receipts_and_current_zips(self):
        import backups.retirement as retirement
        import re
        self.legacy(name='Finished', loose=True, matching_audio=True)
        self.legacy(name='Unfinished', cleanup=False, matching_audio=True)
        self.repair()
        before = sort.file_manifest(self.library)
        staging = sort.file_manifest(self.stage)
        with redirect_stdout(StringIO()) as out:
            retirement.retire()
        self.assertIn('--discard-history', out.getvalue(), out.getvalue())
        token = re.search(r'--discard-history ([0-9a-f]{20})', out.getvalue())[1]
        self.assertEqual(2, len(list((self.backup/'Originals').rglob('*.zip'))))
        retirement.retire(token)
        remaining, = (self.backup/'Originals').rglob('*.zip')
        self.assertTrue(remaining.name.startswith('Unfinished--'))
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertEqual(staging, sort.file_manifest(self.stage))
        self.assertFalse((layout.state(self.backup)/'source-snapshots').exists())
        report = layout.audit(self.backup, deep=True)
        self.assertEqual([], report['unbound_journals'])
        self.assertEqual([], report['unbound_zips'])
        self.assertEqual(4, report['visible_zips']['Library'])

    def test_insufficient_space_stops_before_cutover_leaves_source_and_rollback_bytes(self):
        self.legacy(cleanup=False)
        old = sort.file_manifest(self.backup)
        with patch.object(layout.shutil,'disk_usage',return_value=shutil.disk_usage(self.script)._replace(free=0)):
            with self.assertRaisesRegex(SystemExit,'Available'):
                self.repair()
        self.assertEqual(old, sort.file_manifest(self.backup))
        self.assertEqual(self.inbox_before, sort.file_manifest(self.inbox))
        self.assertEqual(self.stage_before, sort.file_manifest(self.stage))
        self.assertIsNone(layout.active(self.backup))
        self.assertFalse((layout.state(self.backup)/layout.PENDING).exists())
        self.repair()

    def test_unknown_file_reported_then_preserved_with_matching_external_copy(self):
        self.legacy()
        note=self.backup/'Owner notes.txt'
        note.write_bytes(b'important history')
        mirror=self.root/'Mirror'
        mirror.mkdir()
        (mirror/note.name).write_bytes(b'other history')
        with self.assertRaisesRegex(SystemExit,'Owner notes'):
            self.repair()
        with self.assertRaisesRegex(SystemExit,'checksum differs'):
            self.repair('--backup-copy', str(mirror))
        self.assertEqual(b'important history',note.read_bytes())
        shutil.copyfile(note,mirror/note.name)
        self.repair('--backup-copy',str(mirror))
        held=layout.state(self.backup)/'v1-rollback'/'loose'/note.name
        self.assertEqual(b'important history',held.read_bytes())
        self.assertFalse(note.exists())
        snapshots.relocate(self.backup,restore=True)
        self.assertEqual(b'important history',note.read_bytes())

    def test_corrupt_original_after_source_purge_never_produces_success(self):
        self.legacy()
        blob, = (self.backup/'Originals'/'Shared'/'sha256').rglob('*.zip')
        blob.write_bytes(b'changed')
        with self.assertRaises(SystemExit):
            self.repair()
        self.assertIsNone(layout.active(self.backup))
        self.assertEqual(b'changed',blob.read_bytes())

    def test_unicode_path_referenced_by_nested_runtime_state_stays_in_place(self):
        self.repair()
        note = self.backup/'Édition notes.txt'
        note.write_text('history')
        mirror = self.root/'Verified mirror'
        mirror.mkdir()
        shutil.copyfile(note,mirror/note.name)
        owner = self.script/'.mixie_state'/'recovery'
        owner.mkdir()
        (owner/'active.json').write_text(json.dumps({'path':str(note)},ensure_ascii=True))
        with self.assertRaisesRegex(SystemExit,'Runtime state may reference'):
            self.repair('--backup-copy',str(mirror))
        self.assertEqual('history',note.read_text())

    def test_public_repair_resumes_interrupted_archive_copy(self):
        self.legacy(cleanup=False)
        copy = layout._confirmed_copy
        def interrupted(*args):
            copy(*args)
            raise OSError('simulated loss of power')
        with patch.object(layout,'_confirmed_copy',side_effect=interrupted):
            with self.assertRaisesRegex(SystemExit,'loss of power'):
                self.repair()
        self.assertTrue((layout.state(self.backup)/layout.PENDING).exists())
        self.assertEqual(self.inbox_before,sort.file_manifest(self.inbox))
        self.repair()
        self.assertFalse((layout.state(self.backup)/layout.PENDING).exists())
        self.assertEqual(self.stage_before,sort.file_manifest(self.stage))

    def test_interrupted_legacy_album_pair_finishes_without_source_cleanup(self):
        self.delivery(verified=('First','Second'))
        with patch.object(final,'_write_zip',side_effect=OSError('out of space')):
            count, problems = final.finish_verified_albums(mixie,self.albums)
        self.assertEqual(0,count)
        self.assertTrue(problems)
        self.assertTrue(list((self.backup/'Originals'/'Shared').rglob('*.zip')))
        self.repair()
        self.assertEqual({'Library':2, 'Originals':1}, layout.visible_tree(self.backup)['visible_zips'])
        self.assertEqual(self.stage_before,sort.file_manifest(self.stage))
        self.assertEqual(self.inbox_before,sort.file_manifest(self.inbox))

    def test_partial_migration_resumes_only_after_verifying_its_prefix(self):
        self.legacy(cleanup=False)
        src, dest, digest = next(job for job in layout.proposal(self.backup)[2]
                                 if job[1].is_relative_to(self.backup))
        work = layout.directory(layout.state(self.backup)/'work',create=True)
        partial = work/(digest+'.copy-partial')
        prefix = src.read_bytes()[:115]
        partial.write_bytes(b'wrong contents')
        with self.assertRaisesRegex(SystemExit,'partial differs'):
            self.repair()
        self.assertFalse(dest.exists())
        self.assertEqual(b'wrong contents',partial.read_bytes())
        partial.write_bytes(prefix)
        copied_from = []
        copy = shutil.copyfileobj
        def observe(source, target, size):
            copied_from.append(source.tell())
            return copy(source, target, size)
        with patch.object(layout.shutil, 'copyfileobj', side_effect=observe):
            self.repair()
        self.assertIn(len(prefix), copied_from)
        self.assertFalse(partial.exists())
        self.assertEqual(digest,sort.file_checksum(dest).hex())

    def test_publication_interrupted_between_link_and_journal_can_resume(self):
        self.repair()
        self.delivery(verified=('First','Second'))
        import mixie_shared_originals as store
        save = store._save_journal
        def stop(path, row):
            if row['state'] == 'published':
                raise OSError('interrupted before publication receipt')
            return save(path,row)
        with patch.object(store,'_save_journal',side_effect=stop):
            count, errors = final.finish_verified_albums(mixie,self.albums)
        self.assertEqual(0,count)
        self.assertTrue(errors)
        original, = (self.backup/'Originals').rglob('*.zip')
        self.assertEqual(2,original.stat().st_nlink)
        self.assertIn('1 Originals, 2 Library', self.repair())
        self.assertEqual(1,original.stat().st_nlink)
        self.repair()
        self.assertEqual(self.inbox_before,sort.file_manifest(self.inbox))

    def test_verified_purchase_without_an_album_receipt_is_reported_by_deep_repair(self):
        self.repair()
        self.delivery(verified=('First','Second'))
        with patch.object(final,'_write_zip',side_effect=OSError('full disk')):
            count, errors = final.finish_verified_albums(mixie,self.albums)
        self.assertEqual(0,count)
        self.assertTrue(errors)
        with patch.object(mixie,'_verified_imports',return_value={}):
            with self.assertRaisesRegex(SystemExit,'without a verified receipt'):
                self.repair()
        self.assertEqual(self.inbox_before,sort.file_manifest(self.inbox))
        self.assertIn('1 Originals, 2 Library', self.repair())

    def test_new_startup_does_not_automatically_copy_or_relocate_legacy_payloads(self):
        self.legacy(loose=True)
        original = sort.file_manifest(self.backup)
        with self.assertRaisesRegex(ValueError, 'older ledger'):
            mixie._prepare_artist_archives()
        self.assertEqual(original, sort.file_manifest(self.backup))
        self.assertFalse(layout.active(self.backup))

    def test_malformed_delivery_reaches_terminal_and_gui_summary_on_empty_inbox_scan(self):
        path=self.inbox/'The Offspring.zip'
        with warnings.catch_warnings(), zipfile.ZipFile(path,'w') as z:
            warnings.simplefilter('ignore',UserWarning)
            z.writestr('Americana/01.flac', b'audio')
            z.writestr('Americana/cover.jpg', b'first')
            z.writestr('Americana/cover.jpg', b'second')
        digest=sort.file_checksum(path)
        output=StringIO()
        events=[]
        with (patch.object(mixie.sys,'argv',['mixie.py','--auto-ingest']),
              patch.object(mixie,'get_acoustid_client_key',return_value='fake'),
              patch.object(mixie.terminal.mixie_events,'emit',side_effect=lambda event,**data:events.append((event,data))),
              redirect_stdout(output)):
            mixie.main()
        self.assertIn('Deferred: 1', output.getvalue())
        self.assertIn('Inbox deliveries deferred before scanning: 1', output.getvalue())
        summary, = [data for event,data in events if event=='run_summary']
        self.assertIn('The Offspring.zip', summary['inbox_deferred'][0])
        self.assertIn('Americana/cover.jpg',summary['inbox_deferred'][0])
        self.assertEqual(0,summary['needs_review'])
        self.assertEqual(digest,sort.file_checksum(path))
        self.assertEqual({},sort.file_manifest(self.stage))
        self.assertEqual({'Library'},{p.name for p in self.backup.iterdir()})
