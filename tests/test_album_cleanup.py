"""Verified folders inside old multi-album deliveries, including parked views."""
from pathlib import Path
import os
import shutil
import sys
from unittest.mock import patch

import mixie
import mixie_finalizer as final
import mixie_staging as staging
import sort
from ingest import album_cleanup
from test_staged_completion import StagedFixture


class SharedFolders(StagedFixture):
    def add(self, *names):
        for name in names:
            titles = [name + ' opener', name + ' closer']
            self.release(name, name, 'Band', titles)
            for i, title in enumerate(titles, 1):
                self.song('Band/' + name, f'{name}-{i}.flac', name, 'Band', title, f'{name}-{i}', f'{i}/2')

    def ingest_except(self, *pending):
        preview = mixie.preview_album

        def defer(album, *args, **kwargs):
            if album['album'] in pending:
                raise ValueError('Still in review')
            return preview(album, *args, **kwargs)

        with patch.object(mixie, 'preview_album', side_effect=defer):
            self.ingest()
        self.assertEqual(sorted(pending), sorted(q['album'] for q in mixie.load_review_queue()), self.log.getvalue())

    def parked(self):
        # Reproduce an older installation with physical parked albums.
        sort.staging_db.legacy().mkdir(exist_ok=True)
        self.add('First', 'Other')
        with (patch.object(album_cleanup, 'select', return_value=None),
              patch.object(staging, 'compact_view')):
            self.ingest_except('Other')
        plans = staging.records()
        self.assertTrue(staging._held(plans['Band - First']).exists(), self.log.getvalue())
        row, = final._state()['finalized'].values()
        return row

    def command(self, *args):
        with patch.object(sys, 'argv', ['mixie.py', '--cleanup-albums', *args]), \
             patch.object(mixie, 'get_acoustid_client_key', side_effect=AssertionError('offline only')):
            return mixie.main()

    def assert_closed(self, row):
        self.assertFalse((self.inbox/'Band/First').exists(), self.log.getvalue())
        self.assertFalse((Path(row['sources'][0]['stage'])/'First').exists())
        self.assertFalse((self.stage/'Band - First').exists())
        self.assertFalse(staging._held(row['import_receipt']['source_manifest']['provenance']).exists())
        self.assertNotIn('Band - First', staging.records())
        self.assertTrue((self.stage/'Band - Other').exists())
        self.assertIsNone(final._state()['active'])
        final._validate_archives(row)
        self.assertTrue(final.is_album_finalized(mixie, row, expected_fingerprint=row['fingerprint']))

    def test_auto_ingest_releases_finished_branch_and_last_review_clears_parent(self):
        self.add('First', 'Other')
        before = sort.file_manifest(self.inbox/'Band/Other')
        self.ingest_except('Other')
        row, = final._state()['finalized'].values()
        self.assert_closed(row)
        self.assertEqual(before, sort.file_manifest(self.inbox/'Band/Other'))
        self.assertNotIn(final.SHARED_UNRESOLVED, self.log.getvalue())
        self.ingest()
        self.assertFalse(list(self.inbox.iterdir()), self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()))
        self.assertEqual(2, len(final._state()['finalized']))
        self.assertFalse(mixie.load_review_queue())
        final._validate_archives(row)

    def test_offline_preview_then_apply_keeps_review_and_is_repeatable(self):
        row = self.parked()
        saved = mixie.load_review_queue()
        plans = staging.records()
        before = sort.file_manifest(self.inbox)
        self.assertEqual(1, self.command())
        self.assertEqual(before, sort.file_manifest(self.inbox))
        self.assertEqual(plans, staging.records())
        self.assertEqual(1, self.command('--apply'))
        self.assert_closed(row)
        self.assertEqual(saved, mixie.load_review_queue())
        self.assertEqual(plans['Band - Other'], staging.records()['Band - Other'])
        self.assertEqual(0, self.command('--apply'))
        self.assertEqual(saved, mixie.load_review_queue())

    def test_two_rounds_preserve_the_original_review_identity_and_each_closed_receipt(self):
        self.add('First', 'Other', 'Last')
        (self.inbox/'Band/label.txt').write_text('shared sleeve notes')
        self.ingest_except('Other', 'Last')
        plan = staging.records()['Band - Last']
        self.ingest_except('Last')
        self.assertEqual(plan, staging.records()['Band - Last'])
        self.assertEqual({'Last', 'label.txt'}, {p.name for p in (self.inbox/'Band').iterdir()})
        self.assertEqual({'Band - Last'}, set(staging.records()))
        self.ingest()
        self.assertFalse(list(self.inbox.iterdir()), self.log.getvalue())
        self.assertEqual(3, len(final._state()['finalized']))
        for row in final._state()['finalized'].values():
            final._validate_archives(row)
            self.assertTrue(final.is_album_finalized(mixie, row))

    def test_stage_only_cleanup_does_not_require_an_inbox_copy(self):
        self.add('First', 'Other')
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Band')
        self.ingest_except('Other')
        row, = final._state()['finalized'].values()
        self.assert_closed(row)
        self.assertFalse(list(self.inbox.iterdir()))

    def test_changed_bytes_in_any_copy_or_zip_stop_before_moving_anything(self):
        row = self.parked()
        plan = staging.records()['Band - First']
        for path in (Path(row['library']['path']), next(Path(row['library_root']).glob('*.flac')),
                     self.inbox/'Band/First/cover.png', Path(row['sources'][0]['stage'])/'First/First-1.flac',
                     staging._held(plan)/'First-2.flac'):
            with self.subTest(path=path):
                old = path.read_bytes()
                path.write_bytes(b'changed')
                with self.assertRaises(final.FINALIZATION_ERRORS):
                    self.command('--apply')
                self.assertTrue(staging._held(plan).is_dir())
                self.assertTrue((self.inbox/'Band/First').is_dir())
                self.assertTrue((self.inbox/'Band/Other').is_dir())
                self.assertIsNone(final._state()['active'])
                path.write_bytes(old)
        self.assertEqual(1, self.command('--apply'))

    def test_unexpected_file_or_link_in_shared_folder_blocks_cleanup(self):
        row = self.parked()
        extra = self.inbox/'Band/First/added'
        extra.write_bytes(b'unrelated')
        with self.assertRaises(RuntimeError):
            self.command('--apply')
        extra.unlink()
        extra.symlink_to(self.inbox/'Band/Other', target_is_directory=True)
        with self.assertRaises(ValueError):
            self.command('--apply')
        self.assertTrue((self.inbox/'Band/Other/Other-1.flac').exists())
        self.assertTrue((Path(row['sources'][0]['stage'])/'First').is_dir())
        self.assertIsNone(final._state()['active'])

    def test_interrupted_quarantine_requires_authorization_and_valid_backup_on_resume(self):
        row = self.parked()
        queue = mixie.load_review_queue()
        rename = os.rename

        def stop_after_one_move(src, dest):
            rename(src, dest)
            raise OSError('power lost')

        with patch.object(os, 'rename', side_effect=stop_after_one_move), self.assertRaisesRegex(OSError, 'power lost'):
            self.command('--apply')
        self.assertEqual('prepared', final._state()['active']['phase'])
        self.assertFalse(final.resume_cleanup())
        path = Path(row['library']['path'])
        data = path.read_bytes()
        path.write_bytes(b'damaged')
        with self.assertRaises(final.FINALIZATION_ERRORS):
            final.resume_cleanup(allow_source_cleanup=True)
        self.assertEqual('prepared', final._state()['active']['phase'])
        path.write_bytes(data)
        self.command('--apply')
        self.assert_closed(row)
        self.assertEqual(queue, mixie.load_review_queue())

    def test_interrupted_purge_or_index_update_recovers_without_reimport(self):
        row = self.parked()
        remove = shutil.rmtree

        def stop_after_delete(path):
            remove(path)
            raise OSError('power lost')

        with patch.object(shutil, 'rmtree', side_effect=stop_after_delete), self.assertRaisesRegex(OSError, 'power lost'):
            self.command('--apply')
        self.assertEqual('purging', final._state()['active']['phase'])
        with patch.object(staging, '_save', side_effect=OSError('interrupted index')), \
             self.assertRaisesRegex(OSError, 'interrupted index'):
            self.command('--apply')
        self.assertEqual('purging', final._state()['active']['phase'])
        self.command('--apply')
        self.assert_closed(row)
        self.assertEqual(1, len(final._state()['finalized']))

    def test_workstation_finish_can_clear_older_parked_views_without_scanning(self):
        row = self.parked()
        with patch.object(sys, 'argv', ['mixie.py', '--finalize-verified', '--allow-source-cleanup']), \
             patch.object(mixie, 'preview_album', side_effect=AssertionError('unnecessary rescan')):
            mixie.main()
        self.assert_closed(row)
        self.assertEqual(['Other'], [q['album'] for q in mixie.load_review_queue()])

    def test_finished_and_unresolved_tracks_in_one_subfolder_stay_together(self):
        self.add('First', 'Other')
        for track in (self.inbox/'Band/Other').glob('*.flac'):
            track.rename(self.inbox/'Band/First'/track.name)
        before = sort.file_manifest(self.inbox)
        self.ingest_except('Other')
        self.assertEqual(before, sort.file_manifest(self.inbox))
        self.assertEqual(0, self.command('--apply'))
        self.assertIn(final.SHARED_UNRESOLVED, self.log.getvalue())

    def test_no_cleanup_without_authorization(self):
        row = self.parked()
        before = sort.file_manifest(self.inbox)
        with mixie.ingest_session():
            count, messages = final.finish_verified_albums(mixie, {}, allow_source_cleanup=False)
        self.assertEqual(0, count)
        self.assertTrue(any(m.endswith(final.SHARED_UNRESOLVED) for m in messages))
        self.assertEqual(before, sort.file_manifest(self.inbox))
        self.assertTrue(staging._held(row['import_receipt']['source_manifest']['provenance']).is_dir())

    def test_unbacked_extra_or_another_transaction_cannot_authorize_removal(self):
        from copy import deepcopy
        row = self.parked()
        plans = staging.records()
        self.assertIsNotNone(album_cleanup.select(plans, [row]))
        changed = deepcopy(row)
        changed['library_hashes'] = {p: h for p, h in row['library_hashes'].items() if p.endswith('.flac')}
        self.assertIsNone(album_cleanup.select(plans, [changed]))
        changed = deepcopy(plans)
        other = changed['Band - Other']['transactions']
        other[next(iter(other))] = 'a' * 32
        self.assertIsNone(album_cleanup.select(changed, [row]))
        self.assertTrue((self.inbox/'Band/First').is_dir())

    def test_shared_zip_is_indivisible(self):
        import zipfile
        self.add('First', 'Other')
        shared = self.inbox/'Band'
        with zipfile.ZipFile(self.inbox/'Band.zip', 'w') as archive:
            for path in shared.rglob('*'):
                if path.is_file():
                    archive.write(path, path.relative_to(shared))
        shutil.rmtree(shared)
        self.ingest_except('Other')
        self.assertTrue((self.inbox/'Band.zip').is_file())
        self.assertEqual(0, self.command('--apply'))
        self.assertIn(final.SHARED_UNRESOLVED, self.log.getvalue())
        self.ingest()
        self.assertFalse(list(self.inbox.iterdir()), self.log.getvalue())
