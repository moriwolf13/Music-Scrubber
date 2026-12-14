from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json
from unittest.mock import patch
import zipfile

from support import WorkspaceCase
import test_finalization_integration_stabilization as fixtures
import legacy_archive as archive
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_shared_originals as store
import sort


import archive_history


class ArtistZipTests(archive_history.SharedDeliveryHistory):
    delivery = fixtures.FinalizationIntegrationTests.delivery

    def setup_legacy(self):
        self.delivery()
        count, errors = final.finish_verified_albums(mixie,self.albums)
        self.assertEqual((1,[]),(count,errors))
        return final._state()

    def test_verified_migration_reopens_identical_album_and_reconstructs_originals(self):
        old = self.setup_legacy()
        old_manifest = sort.file_manifest(self.backup)
        report,marker,jobs = layout.proposal(self.backup,deep=True)
        self.assertEqual(old_manifest,sort.file_manifest(self.backup))
        self.assertEqual(1,len(marker['legacy']))
        layout.activate(self.backup)
        self.assertEqual(old,final._state())
        self.assertTrue(final.is_album_finalized(mixie,self.issue))
        layout.retire(self.backup)
        layout.retire(self.backup)
        self.assertTrue(final.is_album_finalized(mixie,self.issue))
        report = layout.audit(self.backup,deep=True)
        self.assertEqual([],report['nonconforming_files'])
        self.assertEqual([],report['unexpected_directories'])
        self.assertEqual({'Library':1,'Originals':1},report['visible_zips'])
        original, = (self.backup/'Originals'/'Synthetic Artist').glob('*.zip')
        with zipfile.ZipFile(original) as z:
            self.assertEqual(self.payload,{i[6:]:z.read(i) for i in z.namelist() if i.startswith('files/')})
        library, = (self.backup/'Library'/'Synthetic Artist').glob('*.zip')
        with zipfile.ZipFile(library) as z:
            self.assertEqual((self.library/'Synthetic Artist'/'Album'/'cover.jpg').read_bytes(),z.read('cover.jpg'))
        self.assertEqual(self.inbox_before,sort.file_manifest(self.inbox))

    def test_interrupted_activation_resumes_and_unknown_material_stays(self):
        self.setup_legacy()
        sentinel = self.backup/'owner-notes.txt'
        sentinel.write_text('keep me')
        original = layout._confirmed_copy
        def fail(src,dst,digest,scratch):
            original(src,dst,digest,scratch)
            raise OSError('simulated power loss')
        with patch.object(layout,'_confirmed_copy',side_effect=fail), self.assertRaises(OSError):
            layout.activate(self.backup)
        self.assertIsNone(layout.active(self.backup))
        with self.assertRaisesRegex(RuntimeError,'migration'):
            with mixie.ingest_session(): pass
        layout.activate(self.backup)
        layout.retire(self.backup)
        self.assertEqual('keep me',sentinel.read_text())
        self.assertIn('owner-notes.txt',layout.audit(self.backup)['nonconforming_files'])

    def test_damaged_original_blocks_cutover_and_cleanup(self):
        self.setup_legacy()
        blob, = (self.backup/'Originals'/'Shared'/'sha256').rglob('*.zip')
        blob.write_bytes(b'damaged')
        with self.assertRaises((ValueError,RuntimeError,zipfile.BadZipFile)):
            layout.activate(self.backup)
        self.assertIsNone(layout.active(self.backup))
        self.assertEqual(self.stage_before,sort.file_manifest(self.stage))

    def test_fresh_artist_store_uses_delivery_identity_and_external_state(self):
        self.delivery(shared=True)
        layout.activate(self.backup)
        with patch.object(layout,'delivery_artist',return_value='Synthetic Artist'):
            count, problems = final.finish_verified_albums(mixie,self.albums,allow_source_cleanup=True)
            self.assertEqual(1,count)
            self.assertTrue(any('unresolved' in p for p in problems))
            self.assertTrue(self.source.is_dir())
            self.assertEqual((0,problems),final.finish_verified_albums(mixie,self.albums,allow_source_cleanup=True))
        self.assertEqual({'Library':1,'Originals':1},layout.audit(self.backup,deep=True)['visible_zips'])
        self.assertEqual([],layout.audit(self.backup)['nonconforming_files'])
        self.assertTrue((layout.state(self.backup)/final.LEDGER_NAME).is_file())
        self.assertEqual(1,len(list((layout.state(self.backup)/'deliveries').glob('*.json'))))

    def test_rollback_restores_exact_v1_journal_and_blob_paths(self):
        self.setup_legacy()
        old = sort.file_manifest(self.backup)
        layout.activate(self.backup)
        layout.retire(self.backup)
        layout.rollback(self.backup)
        self.assertIsNone(layout.active(self.backup))
        self.assertTrue(final.is_album_finalized(mixie,self.issue))
        now = sort.file_manifest(self.backup)
        self.assertTrue(all(now[k] == v for k,v in old.items()))

    def test_rollback_after_new_work_refuses_without_blocking_ingest(self):
        layout.activate(self.backup)
        doc = final._state()
        doc['completed']['new-work'] = {}
        final._write(doc)
        with self.assertRaisesRegex(ValueError,'transaction'):
            layout.rollback(self.backup)
        self.assertFalse((layout.state(self.backup)/layout.PENDING).exists())


    def test_empty_v1_recovery_directories_retire_and_return_on_rollback(self):
        for name in layout.RECOVERY_DIRS:
            (self.backup/name).mkdir()
        layout.activate(self.backup)
        layout.retire(self.backup)
        self.assertEqual([], layout.audit(self.backup)['unexpected_directories'])
        layout.rollback(self.backup)
        self.assertTrue(all((self.backup/name).is_dir() for name in layout.RECOVERY_DIRS))


class LooseLegacyRecoveryTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        import shutil
        import mixie_legacy_snapshots as snapshots
        self.shelf = snapshots
        song = self.track_path('OldDelivery/Album/01.flac', b'unchanged original')
        with redirect_stdout(StringIO()):
            self.snapshot = archive.backup_staged_import({'tracks':[{'path':song}]})
        self.tmpzip = self.backup/'.mixie-zip-test1234.tmp'
        self.tmpzip.write_bytes(b'partial ZIP bytes with an unknown completeness status')
        self.mirror = self.root/'External-mirror'
        shutil.copytree(self.backup,self.mirror)
        layout.activate(self.backup)

    def test_shelve_requires_an_independent_verified_mirror_and_restores_all_paths(self):
        before = sort.file_manifest(self.backup)
        plan = self.shelf.plan(self.backup,self.mirror)
        self.assertEqual({self.snapshot.name,self.tmpzip.name},set(plan['items']))
        self.assertEqual(before,sort.file_manifest(self.backup))
        self.shelf.relocate(self.backup,self.mirror)
        self.shelf.relocate(self.backup,self.mirror)
        self.assertEqual([],layout.audit(self.backup,deep=True)['nonconforming_files'])
        self.assertEqual([],layout.audit(self.backup)['unexpected_directories'])
        with self.assertRaisesRegex(ValueError,'unshelve'):
            layout.rollback(self.backup)
        self.shelf.relocate(self.backup,restore=True)
        self.assertEqual(before,sort.file_manifest(self.backup))
        layout.rollback(self.backup)

    def test_mismatched_mirror_external_claim_and_unknown_item_stay_safe(self):
        sentinel = self.backup/'owner-private.txt'
        sentinel.write_text('keep')
        duplicate = self.mirror/self.tmpzip.name
        duplicate.write_text('different bytes')
        with self.assertRaisesRegex(ValueError,'checksum differs'):
            self.shelf.relocate(self.backup,self.mirror)
        duplicate.write_bytes(self.tmpzip.read_bytes())
        claim = self.script/'.retired_import_receipts.json'
        claim.write_text(json.dumps({'legacy_pin':str(self.snapshot)}))
        with self.assertRaisesRegex(ValueError,'may reference'):
            self.shelf.relocate(self.backup,self.mirror)
        claim.unlink()
        self.shelf.relocate(self.backup,self.mirror)
        self.assertEqual('keep',sentinel.read_text())

    def test_interrupted_move_can_resume_or_restore_from_either_side(self):
        before = sort.file_manifest(self.backup)
        move = layout.rename_noreplace
        def stop(src,dst):
            move(src,dst)
            raise OSError('power loss')
        with patch.object(layout,'rename_noreplace',side_effect=stop), self.assertRaises(OSError):
            self.shelf.relocate(self.backup,self.mirror)
        with self.assertRaisesRegex(RuntimeError,'loose backup'):
            with mixie.ingest_session(): pass
        self.shelf.relocate(self.backup,self.mirror)
        with patch.object(layout,'rename_noreplace',side_effect=stop), self.assertRaises(OSError):
            self.shelf.relocate(self.backup,restore=True)
        self.shelf.relocate(self.backup,restore=True)
        self.assertEqual(before,sort.file_manifest(self.backup))
