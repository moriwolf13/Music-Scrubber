"""Offline staging tests. All music and state belong to the isolated fixture."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
from unittest.mock import patch

from backups import retirement, storage
from ingest import compact, album_cleanup, records
import mixie
import mixie_finalizer as final
import mixie_staging as stage
import sort
from support import WorkspaceCase, make_audio
from test_staged_completion import StagedFixture


class Detached(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.track = make_audio(self.library/'Group/Record/Song.flac', artist='Group', title='Song')
        self.out = StringIO()
        self.stack.enter_context(redirect_stdout(self.out))
        with patch.object(mixie.sys, 'argv', ['mixie.py', '--backup-library']):
            mixie.main()
        records.legacy().mkdir()

    def source(self, name='Old download', extra=None):
        key = sort.staging_import_name(name, 'directory')
        path = sort.original_store(create=True)/key
        path.mkdir()
        shutil.copyfile(self.track, path/'Old title.flac')
        if extra:
            (path/extra).write_bytes(b'only copy')
        payload = sort.file_manifest(path)
        receipt = sort._staging_record(Path(name), key, 'directory', None, payload)
        receipt.update(state='committed', album_storage='private', album_organization=True)
        sort._atomic_json(sort._provenance_path(key), receipt)
        return path, receipt

    def preview(self, token=None):
        return compact.run(mixie, token, progress=lambda *_: None)

    def build_interrupted(self, root=None, name='.mixie-pending-album-t7_3q509'):
        path = (root or records.root()) / name
        (path/'album').mkdir(parents=True)
        shutil.copyfile(self.track, path/'album/Before import.flac')
        return path

    def test_interrupted_assembly_after_copy_requires_exact_readback_and_confirmation(self):
        source, _ = self.source()
        path = self.build_interrupted()
        before = sort.file_manifest(self.script)
        original_readback = compact.retirement._readback
        with patch.object(compact.retirement, '_readback', wraps=original_readback) as check:
            plan = self.preview()
        self.assertEqual(check.call_count, 1)
        self.assertEqual(before, sort.file_manifest(self.script))
        self.assertEqual(plan.eligible, 2*self.track.stat().st_size)
        self.assertIn('1/1 exact library and ZIP matches', plan.summary())
        self.assertNotIn('No active album mapping', plan.summary())
        self.assertTrue(plan.can_apply)
        self.assertEqual(storage.staging_sizes()['Unfinished staging'], self.track.stat().st_size)
        originals = sort.file_manifest(self.backup), sort.file_manifest(self.library)
        self.preview(plan.token)
        self.assertFalse(path.exists())
        self.assertFalse(source.exists())
        self.assertEqual(originals, (sort.file_manifest(self.backup), sort.file_manifest(self.library)))
        self.assertFalse(self.preview().can_apply)

    def test_retagged_build_needs_an_exact_source_that_survives_cleanup(self):
        from mutagen.flac import FLAC
        folder = self.build_interrupted()
        early = folder/'album/Before import.flac'
        tags = FLAC(early)
        tags['title'] = ['Earlier tags']
        tags.save()
        self.assertTrue(self.preview().blocked)
        source, _ = self.source()
        original = source/'Old title.flac'
        shutil.copyfile(early, original)
        receipt = sort.staging_provenance(source.name, verify_payload=False)
        receipt['payload_hashes'] = sort.file_manifest(source)
        sort._atomic_json(sort._provenance_path(source.name), receipt)
        # Scheduled for removal, so it cannot count as the surviving copy.
        self.assertTrue(self.preview().blocked)
        mixie.save_review_queue([dict(import_name=source.name, tracks=['Review/item.flac'])])
        plan = self.preview()
        self.assertTrue(plan.can_apply, plan.summary())
        self.assertIn('matching backed-up audio 1/1', plan.summary())
        self.assertIn('Exact saved source 1/1', plan.summary())
        original.write_bytes(b'changed since preview')
        with self.assertRaises(RuntimeError):
            self.preview(plan.token)
        self.assertTrue(early.exists())
        self.assertTrue(self.preview().blocked)
        shutil.copyfile(early, original)
        self.preview(self.preview().token)
        self.assertEqual(sort.file_manifest(source), receipt['payload_hashes'])
        self.assertFalse(folder.exists())
        self.assertTrue(mixie.load_review_queue())

    def test_partial_or_extra_file_keeps_whole_copy_and_disables_all_cleanup(self):
        source, _ = self.source()
        path = self.build_interrupted()
        (path/'album/Second.flac').write_bytes(b'partial')
        (path/'album/Poster.pdf').write_bytes(b'only copy')
        before = sort.file_manifest(self.script)
        data = storage.action({'action':'staging_preview'}, lambda *_: None)
        self.assertTrue(data['blocked'])
        self.assertFalse(data['can_compact'])
        self.assertFalse(data['token'])
        for label in (path.name, '1/3 exact', 'Second.flac', 'Poster.pdf', source.name):
            self.assertIn(label, data['message'])
        compact.cli(mixie, [])
        self.assertNotIn('--apply', self.out.getvalue())
        self.assertIn('Saved sources', self.out.getvalue())
        with self.assertRaises(RuntimeError):
            self.preview('1'*20)
        self.assertTrue(sort._provenance_path(source.name).exists())
        self.assertEqual(before, {k:v for k,v in sort.file_manifest(self.script).items()
                                  if k != '.staging-provenance/.lock'})

    def test_pending_assembly_change_or_unfinished_operation_invalidates_approval(self):
        source, _ = self.source()
        path = self.build_interrupted()
        plan = self.preview()
        partial = path/'album/Before import.flac'
        partial.write_bytes(b'incomplete')
        with self.assertRaises(RuntimeError):
            self.preview(plan.token)
        self.assertTrue(source.is_dir())
        self.assertEqual(partial.read_bytes(), b'incomplete')
        shutil.copyfile(self.track, partial)
        plan = self.preview()
        (sort.original_store()/'.mixie-pending-retire-test').mkdir()
        with self.assertRaises(RuntimeError):
            self.preview(plan.token)
        self.assertFalse(self.preview().can_apply)
        self.assertTrue(partial.is_file())
        self.assertTrue(source.is_dir())

    def test_interrupted_folder_with_corrupt_zip_cannot_be_approved(self):
        path = self.build_interrupted()
        (self.backup/'Library/Group/Record.zip').write_bytes(b'damaged')
        plan = self.preview()
        self.assertTrue(plan.blocked)
        self.assertIn(path.name, plan.summary())
        self.assertFalse(plan.can_apply)
        self.assertTrue(path.exists())

    def test_name_alone_or_unrelated_file_cannot_authorize_removal(self):
        path = self.build_interrupted()
        shutil.copyfile(self.track, path/'unexpected.flac')
        self.assertTrue(self.preview().blocked)
        other = self.build_interrupted(self.stage, '.mixie-pending-album-unrecognized')
        self.assertIn(other.name, self.preview().summary())
        self.assertTrue(path.exists())
        self.assertTrue(other.exists())

    def test_new_registry_detects_unfinished_build_without_counting_audio_as_records(self):
        records.legacy().rmdir()
        path = self.build_interrupted(records.current())
        (path/'album/cover.jpg').write_bytes(b'unmatched')
        sizes = storage.staging_sizes()
        self.assertEqual(sizes['Staging records'], 0)
        self.assertEqual(sizes['Unfinished staging'], self.track.stat().st_size+9)
        preview = self.preview()
        self.assertIn(path.name, preview.summary())
        self.assertTrue(preview.blocked)

    def test_extras_require_separate_approval_and_survive_without_new_archives(self):
        folder, _ = self.source(extra='original.cue')
        before = sort.file_manifest(self.script)
        plain = self.preview()
        self.assertNotIn(folder, plain.drops)
        request = dict(action='staging_preview', keep_extras=True)
        data = storage.action(request, lambda *_: None)
        self.assertEqual(data['extra_count'], 1)
        self.assertEqual(data['extra_bytes'], len(b'only copy'))
        self.assertEqual(before, sort.file_manifest(self.script))
        self.assertIn('Net file size reduction', data['message'])
        with self.assertRaisesRegex(RuntimeError, 'preview changed'):
            self.preview(data['token'])
        self.assertTrue(folder.is_dir())
        zips = sort.file_manifest(self.backup/'Library')
        storage.action(dict(request, action='staging_apply', token=data['token']), lambda *_: None)
        target = self.backup/'Recovery'/'Extras'/folder.name
        self.assertEqual((target/'original.cue').read_bytes(), b'only copy')
        self.assertEqual(list(target.iterdir()), [target/'original.cue'])
        self.assertFalse(folder.exists())
        self.assertEqual(sort.file_manifest(self.backup/'Library'), zips)
        self.assertEqual(storage.space()['sizes']['Protected originals'], len(b'only copy'))
        self.assertFalse(compact.run(mixie, keep_extras=True).eligible)
        audit = compact.layout.visible_tree(self.backup)
        self.assertFalse(audit['unexpected_directories'], audit)
        self.assertFalse(audit['nonconforming_files'], audit)

    def test_unknown_file_music_or_live_review_remains_protected_in_extras_mode(self):
        folders = [self.source('Unknown', 'book.rar')[0],
                   self.source('More audio', 'missing.flac')[0],
                   self.source('Album', 'unique.pdf')[0]]
        mixie.save_review_queue([dict(import_name=folders[-1].name, tracks=['Album/Song.flac'])])
        before = sort.file_manifest(sort.original_store())
        plan = compact.run(mixie, keep_extras=True)
        self.assertFalse(plan.extras)
        self.assertFalse(plan.eligible)
        self.assertIn('missing.flac', plan.summary())
        compact.run(mixie, plan.token, keep_extras=True)
        self.assertEqual(before, sort.file_manifest(sort.original_store()))
        self.assertFalse((self.backup/'Recovery').exists())

    def test_conflicting_or_linked_recovery_destination_does_not_overwrite(self):
        folder, _ = self.source(extra='sleeve.pdf')
        plan = compact.run(mixie, keep_extras=True)
        target = plan.extras[folder].destination
        target.mkdir(parents=True)
        (target/'sleeve.pdf').write_bytes(b'previous')
        with self.assertRaises(RuntimeError):
            compact.run(mixie, plan.token, keep_extras=True)
        self.assertEqual(b'previous', (target/'sleeve.pdf').read_bytes())
        (target/'sleeve.pdf').unlink()
        (target/'sleeve.pdf').symlink_to(folder/'sleeve.pdf')
        self.assertFalse(compact.run(mixie, keep_extras=True).eligible)
        self.assertEqual(b'only copy', (folder/'sleeve.pdf').read_bytes())

    def test_failed_copy_and_restart_after_extras_saved_are_lossless(self):
        folder, _ = self.source(extra='about_album')
        before = sort.file_manifest(folder)
        plan = compact.run(mixie, keep_extras=True)
        with patch.object(shutil, 'copyfileobj', side_effect=OSError('full disk')):
            with self.assertRaisesRegex(OSError, 'full disk'):
                compact.run(mixie, plan.token, keep_extras=True)
        self.assertEqual(before, sort.file_manifest(folder))
        self.assertFalse(plan.extras[folder].destination.exists())
        with patch.object(stage, 'remove_copy', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                compact.run(mixie, plan.token, keep_extras=True)
        self.assertEqual(before, sort.file_manifest(folder))
        retry = compact.run(mixie, keep_extras=True)
        self.assertEqual(retry.extra_bytes, 0)
        self.assertEqual(retry.extra_count, 1)
        compact.run(mixie, retry.token, keep_extras=True)
        self.assertFalse(folder.exists())
        self.assertEqual((retry.extras[folder].destination/'about_album').read_bytes(), b'only copy')

    def test_missing_recovery_copy_stops_before_source_cleanup(self):
        folder, _ = self.source(extra='sleeve.jpg')
        plan = compact.run(mixie, keep_extras=True)
        target = plan.extras[folder].destination/'sleeve.jpg'
        original_migrate = records.migrate
        def change(receipts):
            original_migrate(receipts)
            target.write_bytes(b'edited')
        with patch.object(records, 'migrate', side_effect=change):
            with self.assertRaisesRegex(RuntimeError, 'extras differ'):
                compact.run(mixie, plan.token, keep_extras=True)
        self.assertEqual((folder/'sleeve.jpg').read_bytes(), b'only copy')

    def test_relocated_receipt_exact_source_and_no_extra_archive(self):
        path, receipt = self.source()
        before = sort.file_manifest(self.script)
        plan = self.preview()
        self.assertEqual(before, sort.file_manifest(self.script))
        self.assertEqual(plan.eligible, self.track.stat().st_size)
        self.assertEqual(1, len(plan.drops))
        self.assertEqual(1, len(plan.receipts))
        music, backups = sort.file_manifest(self.library), sort.file_manifest(self.backup)
        self.preview(plan.token)
        self.assertEqual(music, sort.file_manifest(self.library))
        self.assertEqual(backups, sort.file_manifest(self.backup))
        self.assertFalse(path.exists())
        self.assertFalse(records.legacy().exists())
        self.assertTrue(records.database().is_file())
        self.assertEqual(sort.staging_provenance(path.name, verify_payload=False), receipt)
        self.assertEqual(0, self.preview().eligible)

    def test_unmatched_track_sidecar_and_review_protect_entire_sources(self):
        paths = [self.source('Unique', 'second.flac')[0], self.source('Art', 'sleeve.pdf')[0],
                 self.source('Review')[0]]
        mixie.save_review_queue([{'import_name': paths[-1].name, 'tracks': ['Review/item.flac']}])
        plan = self.preview()
        self.assertEqual(plan.eligible, 0)
        self.preview(plan.token)
        self.assertTrue(all(path.exists() for path in paths))
        self.assertTrue(mixie.load_review_queue())
        self.assertTrue(records.legacy().is_dir())

    def test_failed_backup_read_is_not_repeated_for_each_drop(self):
        self.source('One')
        self.source('Two')
        with patch.object(compact.retirement, '_readback', side_effect=ValueError('bad archive')) as read:
            plan = self.preview()
        self.assertEqual(read.call_count, 1)
        self.assertFalse(plan.paths)
        self.assertEqual(len(plan.keep), 2)

    def test_only_records_can_change_when_music_needs_protection(self):
        path, receipt = self.source('With booklet', 'booklet.pdf')
        before = sort.file_manifest(path)
        compact.cli(mixie, [])
        self.assertIn('No music copies would be removed', self.out.getvalue())
        preview = storage.action({'action':'staging_preview'}, lambda *_: None)
        self.assertTrue(preview['can_compact'])
        self.assertEqual((0, 1), (preview['eligible'], preview['receipts']))
        storage.action(dict(action='staging_apply', token=preview['token']), lambda *_: None)
        self.assertEqual(sort.file_manifest(path), before)
        self.assertEqual(sort.staging_provenance(path.name), receipt)

    def test_stale_approval_missing_backup_and_edit_fail_closed(self):
        path, _ = self.source()
        plan = self.preview()
        with self.assertRaisesRegex(RuntimeError, 'preview changed'):
            self.preview('0'*20)
        archive = self.backup/'Library/Group/Record.zip'
        saved = archive.read_bytes()
        archive.write_bytes(b'broken')
        with self.assertRaises((RuntimeError, ValueError)):
            self.preview(plan.token)
        archive.write_bytes(saved)
        (path/'Old title.flac').write_bytes(b'edited')
        with self.assertRaisesRegex(RuntimeError, 'preview changed'):
            self.preview(plan.token)
        self.assertEqual((path/'Old title.flac').read_bytes(), b'edited')
        self.assertTrue(sort._provenance_path(path.name).is_file())

    def test_restarted_conversion_after_sql_commit_is_lossless(self):
        path, proof = self.source('Live', 'keep.txt')
        plan = self.preview()
        with patch.object(Path, 'unlink', side_effect=OSError('interrupt')):
            with self.assertRaisesRegex(OSError, 'interrupt'):
                self.preview(plan.token)
        self.assertEqual(sort.staging_provenance(path.name), proof)
        self.preview(self.preview().token)
        self.assertEqual(sort.staging_provenance(path.name), proof)
        self.assertFalse(sort._provenance_path(path.name).exists())
        self.assertEqual(0, self.preview().eligible)

    def test_symlinks_and_pending_cleanup_block_removal(self):
        path, _ = self.source()
        (path/'link').symlink_to(self.track)
        with self.assertRaises((ValueError, RuntimeError)):
            self.preview()
        (path/'link').unlink()
        (records.legacy()/'album-replacement.json').write_text('{}')
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            self.preview()
        self.assertTrue(path.is_dir())

    def test_retest_and_state_sizes_separate_snapshots_without_double_counting_ingest(self):
        records.legacy().rmdir()
        state = self.script/'.mixie_state'
        before = storage.space()['sizes']
        for folder, amount in [('archive-v2/library-snapshots', 21), ('archive-v2/source-snapshots', 8),
                               ('archive-v2/v1-rollback/Originals', 6), ('installers', 5),
                               ('ingest', 7), ('superseded-singles', 12)]:
            path = state/folder/'data'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'a' * amount)
        tree = self.script/'.mixie-retest-sessions'/'session'/'trees'
        tree.mkdir(parents=True, exist_ok=True)
        (tree/'old').write_bytes(b'old')
        history = sort.file_manifest(self.script)
        with patch.object(sort, 'file_checksum', side_effect=AssertionError('no music reads')):
            after = storage.space()['sizes']
        changes = {k: v-before.get(k, 0) for k,v in after.items()
                   if k != 'Available on backup drive' and v != before.get(k, 0)}
        self.assertEqual(changes, {'Library snapshots':21, 'Source snapshots':8, 'Archive rollback':6,
            'Retest sessions':3, 'Other app state':5, 'Earlier singles':12, 'Staging records':7})
        self.assertEqual(history, sort.file_manifest(self.script))

    def test_retest_inventory_refuses_symlinks_without_blocking_separate_staging_preview(self):
        source, _ = self.source()
        sessions = self.script/'.mixie-retest-sessions'
        sessions.mkdir(exist_ok=True)
        (sessions/'link').symlink_to(source, target_is_directory=True)
        with self.assertRaises((RuntimeError, ValueError)):
            storage.history_sizes()
        with patch.object(mixie.sys, 'argv', ['mixie.py', '--compact-staging']):
            mixie.main()
        self.assertIn('History totals unavailable', self.out.getvalue())
        self.assertTrue(source.is_dir())

    def test_storage_counts_sources_only_once(self):
        path, _ = self.source()
        before = storage.space()['sizes']
        self.assertEqual(before['Saved sources'], (path/'Old title.flac').stat().st_size)
        self.assertEqual(before['Active staging'], 0)
        self.assertGreater(before['Staging records'], 0)


class Parked(StagedFixture):
    def partial(self, legacy):
        if legacy:
            records.legacy().mkdir()
        for name in ('First', 'Other'):
            self.release(name, name, 'Band', [name])
            self.song('Purchase/'+name, name+'.flac', name, 'Band', name, name+'-1', '1/1')
        original = mixie.preview_album
        def defer(album, *args, **kwargs):
            if album['album'] == 'Other':
                raise ValueError('Wait')
            return original(album, *args, **kwargs)
        with patch.object(album_cleanup, 'select', return_value=None), patch.object(mixie, 'preview_album', side_effect=defer):
            if legacy:
                with patch.object(stage, 'compact_view'):
                    self.ingest()
            else:
                self.ingest()
        self.assertEqual(['Other'], [r['album'] for r in mixie.load_review_queue()], self.log.getvalue())
        return stage.records()['Band - First']

    def test_new_install_no_per_delivery_json_or_parked_music(self):
        plan = self.partial(False)
        self.assertFalse(records.legacy().exists())
        self.assertTrue(records.database().is_file())
        self.assertEqual([], list(records.root().glob('*.json')))
        self.assertTrue(stage.compacted(plan), self.log.getvalue())
        self.assertFalse(stage._held(plan).exists())
        self.ingest()
        self.assertFalse(mixie.load_review_queue())
        self.assertEqual([], list(self.stage.iterdir()), self.log.getvalue())
        self.assertEqual(2, len(list(self.library.rglob('*.flac'))))

    def test_legacy_view_releases_only_redundant_album_and_resumes(self):
        plan = self.partial(True)
        original = sort.file_manifest(sort.original_store())
        queue = mixie.load_review_queue()
        preview = compact.run(mixie)
        self.assertGreater(preview.eligible, 0, preview.summary())
        self.assertTrue(stage._held(plan).exists())
        compact.run(mixie, preview.token)
        self.assertFalse(stage._held(plan).exists())
        self.assertEqual(original, sort.file_manifest(sort.original_store()))
        self.assertEqual(queue, mixie.load_review_queue())
        self.ingest()
        self.assertFalse(mixie.load_review_queue())
        self.assertEqual([], list(self.stage.iterdir()), self.log.getvalue())

    def test_only_surviving_view_is_protected(self):
        plan = self.partial(True)
        for track in sort.original_store().rglob('First.flac'):
            track.unlink()
        before = sort.file_manifest(stage._held(plan))
        self.assertEqual(0, compact.run(mixie).eligible)
        self.assertEqual(before, sort.file_manifest(stage._held(plan)))

    def switch_inbox(self):
        current = self.home / 'Downloads'
        current.mkdir()
        self.stack.enter_context(patch.object(sort, 'inbox_folder', str(current)))
        return current

    def test_previous_default_inbox_parked_album_preserves_both_inboxes_and_pending_sibling(self):
        plan = self.partial(True)
        (self.inbox/'Purchase').rename(self.root/'Saved purchase')
        current = self.switch_inbox()
        for base in (self.inbox, current):
            (base/'Other download.flac').write_bytes(b'unrelated')
        before = [sort.file_manifest(folder) for folder in (self.inbox, current, sort.original_store())]
        queue, state = mixie.load_review_queue(), final._state()
        preview = compact.run(mixie)
        self.assertIn(plan['import_name'], preview.views, preview.summary())
        self.assertFalse(preview.groups)
        compact.run(mixie, preview.token)
        self.assertEqual(queue, mixie.load_review_queue())
        self.assertEqual(state, final._state())
        self.assertEqual(before, [sort.file_manifest(p) for p in (self.inbox, current, sort.original_store())])
        self.assertTrue(stage.compacted(plan))

    def test_previous_inbox_never_becomes_authority_for_live_removal(self):
        self.full_group()
        self.switch_inbox()
        state = final._state()
        row = next(iter(state['finalized'].values()))
        source = row['sources'][0]
        with self.assertRaisesRegex(RuntimeError, 'escaped'):
            final._check_source_record(source)
        for field, path in [('source', self.root/'Elsewhere'/source['source_name']),
                            ('source', self.inbox/'other'),
                            ('stage', self.stage/source['name'])]:
            with self.assertRaises(RuntimeError):
                final._check_source_record({**source, field:str(path)}, stage_only=True)
        preview = compact.run(mixie)
        self.assertEqual(len(preview.groups), 1, preview.summary())
        compact.run(mixie, preview.token)
        after = final._state()
        self.assertEqual(after['finalized'], state['finalized'])
        self.assertTrue(any(row in t['albums'] and source['name'] in t['stage_only']
                            for t in after['completed'].values()))
        final._validate_archives(row)
        self.assertFalse(stage.records())

    def test_retest_receipt_summary_reuses_verified_files_and_never_converts_at_preview(self):
        self.full_group()
        current = self.switch_inbox()
        plan = compact.run(mixie)
        compact.run(mixie, plan.token)
        state = final._state()
        key, row = next(iter(state['finalized'].items()))
        txn = next(iter(state['completed'].values()))
        refs = row['originals']
        refs['format'] = final.SHARED_ORIGINALS_FORMAT
        ref = next(iter(refs['deliveries'].values()))
        ref.pop('unavailable', None)
        ref['library_retest'] = '9'*24
        txn['albums'] = [row]
        hashes = sort.file_manifest(self.library)
        before = retirement._id(state)
        with patch.object(retirement, '_readback', side_effect=AssertionError('already checked')):
            self.assertIn('1 can use current backups', retirement.retest_summary(state, hashes, self.library))
            self.assertIn('no exact verified output', retirement.retest_summary(state, {}, self.library))
            self.assertIn('not recorded as complete',
                          retirement.retest_summary(dict(state, completed={}), hashes, self.library))
        self.assertEqual(before, retirement._id(state))
        (current/'Purchase').write_bytes(b'new delivery')
        self.assertIn('ownership', retirement.retest_summary(state, hashes, self.library))
        self.assertEqual(retirement._release_closed_pins(state, hashes, self.library), 0)
        self.assertEqual(before, retirement._id(state))
        (current/'Purchase').unlink()
        self.assertEqual(retirement._release_closed_pins(state, hashes, self.library), 1)
        updated = state['finalized'][key]
        self.assertEqual(updated['originals']['format'], final.LIBRARY_ONLY_FORMAT)
        self.assertEqual(next(iter(state['completed'].values()))['albums'], [updated])
        final._validate_archives(updated)

    def test_returning_download_in_either_inbox_invalidates_preview(self):
        self.full_group()
        new = self.switch_inbox()
        before = sort.file_manifest(sort.original_store())
        plan = compact.run(mixie)
        self.assertTrue(plan.groups)
        for base in (self.inbox, new):
            delivery = base/'Purchase'
            delivery.write_bytes(b'new arrival')
            with self.assertRaises(RuntimeError):
                compact.run(mixie, plan.token)
            self.assertFalse(compact.run(mixie).eligible)
            self.assertEqual(delivery.read_bytes(), b'new arrival')
            self.assertEqual(before, sort.file_manifest(sort.original_store()))
            delivery.unlink()

    def test_original_inbox_link_and_late_arrival_are_protected(self):
        self.full_group()
        new = self.switch_inbox()
        self.inbox.rmdir()
        self.inbox.symlink_to(new)
        self.assertFalse(compact.run(mixie).eligible)
        self.inbox.unlink()
        preview = compact.run(mixie)
        self.assertTrue(preview.groups)
        saved = sort.file_manifest(sort.original_store())
        self.inbox.mkdir()
        (self.inbox/'Purchase').write_bytes(b'new arrival')
        _, group, rows = preview.groups[0]
        with self.assertRaises(RuntimeError):
            final._cleanup_sources(group, rows, allow_source_cleanup=True, require_stage_only=True)
        self.assertEqual(saved, sort.file_manifest(sort.original_store()))

    def full_group(self, *, with_extra=False):
        records.legacy().mkdir()
        self.release('both', 'Together', 'Band', ['One', 'Two'])
        for i, title in enumerate(('One', 'Two'), 1):
            self.song('Purchase', title + '.flac', 'Together', 'Band', title, 'both-' + str(i), str(i) + '/2')
        if with_extra:
            # The booklet is shared between two albums and belongs to neither.
            self.release('third', 'Another', 'Band', ['Three'])
            self.song('Purchase', 'Three.flac', 'Another', 'Band', 'Three', 'third-1', '1/1')
            (self.inbox/'Purchase'/'booklet.pdf').write_bytes(b'booklet')
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Purchase')
        with patch.object(final, '_cleanup_sources', side_effect=RuntimeError('offline')):
            self.ingest()
        plans = stage.records()
        with patch.object(stage, 'compact_view'):
            for plan in plans.values():
                stage.park(plan)

    def test_prior_inbox_group_preserves_extras_and_can_verify_after_cleanup(self):
        self.full_group(with_extra=True)
        new = self.switch_inbox()
        preview = compact.run(mixie, keep_extras=True)
        self.assertEqual(len(preview.groups), 1, preview.summary())
        self.assertEqual(preview.extra_count, 1, preview.summary())
        self.assertFalse((self.backup/'Recovery'/'Extras').exists())
        compact.run(mixie, preview.token, keep_extras=True)
        self.assertEqual([p.read_bytes() for p in (self.backup/'Recovery'/'Extras').rglob('booklet.pdf')],
                         [b'booklet'])
        self.assertFalse(stage.records())
        for folder in (self.inbox, new):
            self.assertFalse(any(folder.iterdir()))
        for row in final._state()['finalized'].values():
            final._validate_archives(row)

    def test_fully_archived_group_without_an_inbox_releases_sources_and_keeps_proofs(self):
        self.full_group()
        preview = compact.run(mixie)
        self.assertEqual(1, len(preview.groups), preview.summary())
        library_files = sort.file_manifest(self.library)
        backup_files = sort.file_manifest(self.backup)
        compact.run(mixie, preview.token)
        self.assertEqual(library_files, sort.file_manifest(self.library))
        self.assertEqual(backup_files, sort.file_manifest(self.backup))
        self.assertFalse(records.legacy().exists())
        self.assertFalse(stage.records())
        self.assertFalse(compact.run(mixie).eligible)
        for row in final._state()['finalized'].values():
            final._validate_archives(row)

    def test_workstation_does_not_accept_an_archive_token_for_staging(self):
        self.partial(True)
        with self.assertRaisesRegex(RuntimeError, 'preview changed'):
            storage.action(dict(action='staging_apply', token='wrong'), lambda *_: None)
        preview = storage.action(dict(action='staging_preview'), lambda *_: None)
        self.assertTrue(preview['can_compact'])
        self.assertNotIn('can_finish', preview)
        queue = mixie.load_review_queue()
        storage.action(dict(action='staging_apply', token=preview['token']), lambda *_: None)
        self.assertEqual(queue, mixie.load_review_queue())
