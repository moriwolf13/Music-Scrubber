"""Library-only backup policy against temporary media and real ZIPs."""
from contextlib import redirect_stdout
from io import StringIO
import hashlib
import json
from pathlib import Path
import re
import shutil
from backups import retention
from unittest.mock import patch
import zipfile

from support import WorkspaceCase, make_audio, metadata_record
import audio
import mixie
import mixie_archive_layout as layout
import backups.retirement as retire
import mixie_finalizer as final
import backups.library as backup
import mixie_shared_originals as shared
import mixie_source_librarian as librarian
import sort
import tag


class LibraryBackups(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.album = self.library / 'Artist' / 'Album'
        self.track = self.album / 'Disc 1' / 'Song.flac'
        self.track.parent.mkdir(parents=True)
        self.track.write_bytes(b'audio' * 20000)
        (self.album / 'cover.jpg').write_bytes(b'finished cover')
        self.path = self.backup / 'Library/Artist/Album.zip'
        self.state = layout.state(self.backup)

    def run_backup(self):
        self.output = StringIO()
        with patch.object(mixie.sys, 'argv', ['mixie.py', '--backup-library']), redirect_stdout(self.output):
            mixie.main()
        return self.output.getvalue()

    def missing(self):
        extra = self.library / 'Artist' / 'Other'
        extra.mkdir()
        (extra / 'Song.flac').write_bytes(b'other')
        self.run_backup()
        shutil.rmtree(self.album)
        output = self.run_backup()
        self.assertIn('Artist/Album', output)
        return re.search(r'--resolve-backups ([a-f0-9]+)', output)[1]

    def test_restore_missing_album_and_nested_files(self):
        expected = sort.file_manifest(self.album)
        token = self.missing()
        retention.resolve(token, 'restore')
        self.assertEqual(sort.file_manifest(self.album), expected)
        self.assertTrue(self.path.is_file())
        with self.assertRaises(RuntimeError):
            retention.resolve(token, 'remove')

    def test_decline_removal_and_keep_the_album(self):
        token = self.missing()
        retention.resolve(token, 'retain')
        self.assertNotIn('--resolve-backups', self.run_backup())
        self.assertTrue(self.path.is_file())

    def test_missing_album_requires_fresh_decision(self):
        token = self.missing()
        with self.assertRaises(RuntimeError):
            retention.resolve('bad', 'remove')
        self.assertTrue(self.path.is_file())
        retention.resolve(token, 'remove')
        self.assertFalse(self.path.exists())
        self.assertTrue((self.backup / 'Library/Artist/Other.zip').exists())

    def test_same_album_moved_without_stale_zip(self):
        self.run_backup()
        self.album.rename(self.album.with_name('Renamed'))
        self.run_backup()
        self.assertFalse(self.path.exists())
        self.assertTrue(self.path.with_name('Renamed.zip').exists())

    def test_remove_policy_protects_new_root_and_missing_artist(self):
        for number in range(4):
            path = self.library / 'More' / str(number)
            path.mkdir(parents=True)
            (path / 'other.flac').write_bytes(bytes([number]))
        self.run_backup()
        (self.library / 'Artist').rename(self.script / 'unmounted')
        retention.reconcile(sort.file_manifest(self.library), 'Remove')
        self.assertTrue(self.path.exists())
        self.library.rename(self.library.with_name('old-root'))
        self.library.mkdir()
        (self.library.with_name('old-root') / 'More').rename(self.library / 'More')
        (self.library / 'Artist').mkdir()
        retention.reconcile(sort.file_manifest(self.library), 'Remove')
        self.assertTrue(self.path.exists())

    def test_remove_only_known_missing_album_after_complete_pass(self):
        for number in range(4):
            path = self.album.with_name(str(number))
            path.mkdir()
            (path / 'other.flac').write_bytes(bytes([number]))
        self.run_backup()
        shutil.rmtree(self.album)
        retention.reconcile(sort.file_manifest(self.library), 'Remove')
        self.assertFalse(self.path.exists())
        self.assertEqual(4, len(list(self.path.parent.glob('*.zip'))))

    def test_unique_recording_in_legacy_zip_is_never_offered(self):
        self.run_backup()
        old = self.legacy()
        self.track.write_bytes(b'a different recording')
        self.run_backup()
        with redirect_stdout(StringIO()) as out:
            retire.retire()
        self.assertIn('No verified copy', out.getvalue())
        self.assertNotIn('--discard-history', out.getvalue())
        self.assertTrue(old.exists())

    def test_renaming_and_retagging_preserves_one_zip(self):
        from mutagen.flac import FLAC
        song = make_audio(self.album / '01.flac', title='Old')
        self.run_backup()
        moved = song.rename(self.album / 'Title.flac')
        handle = FLAC(moved)
        handle['title'] = 'Title'
        handle.save()
        self.assertIn('Verified FLAC recording under a new name', self.run_backup())
        self.assertEqual(list(self.backup.rglob('*.zip')), [self.path])
        self.assertEqual(sort.zip_manifest(self.path)['Title.flac'], sort.file_checksum(moved).hex())

    def test_previous_archive_purchase_choice_requires_a_fresh_decision(self):
        import mixie_album_purchase as purchase
        record = purchase.keep_library_record(self.stage / 'download.flac', 'a'*64, self.track, 'b'*64)
        purchase.keep_library_choice(record, save=True)
        previous = dict(record, version=1, choice='keep_library_archive_purchase')
        path, = (self.script / '.mixie_state/purchase-choices').glob('*.json')
        path.write_text(json.dumps(previous))
        self.assertFalse(purchase.keep_library_choice(record))
        with self.assertRaises(ValueError):
            purchase.keep_library_choice(previous, save=True)
        self.assertTrue(purchase.keep_library_choice(record, save=True))
        self.assertTrue(purchase.keep_library_choice(record))

    def test_retirement_recognizes_retagged_flac_and_rejects_audio_change(self):
        real = make_audio(self.album / 'real.flac', title='Tune')
        self.run_backup()
        old = self.legacy()
        from mutagen.flac import FLAC
        tagged = FLAC(real)
        tagged['title'] = 'Tune, retagged'
        tagged.save()
        self.run_backup()
        token = self.preview()
        damaged = bytearray(real.read_bytes())
        damaged[-1] ^= 1
        real.write_bytes(damaged)
        self.run_backup()
        with redirect_stdout(StringIO()) as out:
            retire.retire()
        self.assertNotIn('--discard-history', out.getvalue())
        self.assertTrue(old.exists())
        self.assertTrue(token)

    def test_dirty_mind_numbered_to_title_only_checks_bytes_and_finishes_sweep(self):
        album = self.library / '3OH!3' / 'Dirty Mind (Single)'
        album.mkdir(parents=True)
        track = album / '01 - Dirty Mind.flac'
        track.write_bytes(b'this exact song')
        self.run_backup()
        track.rename(album / 'Dirty Mind.flac')
        self.track.write_bytes(b'newer unrelated album')
        output = self.run_backup()
        self.assertIn('01 - Dirty Mind.flac -> Dirty Mind.flac', output)
        self.assertIn('Verified 3 files in 2 ZIPs', output)
        path = self.backup / 'Library/3OH!3/Dirty Mind (Single).zip'
        with zipfile.ZipFile(path) as z:
            self.assertEqual(set(z.namelist()), {backup.MANIFEST, 'Dirty Mind.flac'})
            self.assertEqual(z.read('Dirty Mind.flac'), b'this exact song')
        self.assertFalse((self.backup / backup.RETAINED).exists())
        with zipfile.ZipFile(self.path) as z:
            self.assertEqual(z.read('Disc 1/Song.flac'), self.track.read_bytes())
        self.assertEqual(retire._readback(self.backup, self.library), sort.file_manifest(self.library))

    def test_unmatched_old_file_kept_once_and_never_retired_with_snapshots(self):
        extra = self.album / 'lost.flac'
        extra.write_bytes(b'only remaining copy')
        self.run_backup()
        old_zip = self.path.read_bytes()
        extra.unlink()
        # Identical bytes in another album cannot explain a missing track here.
        other = self.library / 'Later Artist' / 'Album'
        other.mkdir(parents=True)
        (other/'lost.flac').write_bytes(b'only remaining copy')
        output = self.run_backup()
        self.assertIn('No exact match in this album: lost.flac', output)
        self.assertIn('Verified 3 files in 2 ZIPs', output)
        retained, = (self.backup / backup.RETAINED / 'Artist').glob('*.zip')
        self.assertEqual(retained.read_bytes(), old_zip)
        self.assertNotIn('lost.flac', sort.zip_manifest(self.path))
        self.assertEqual(layout.audit(self.backup, deep=True)['retained_zips'], 1)
        before = sort.file_manifest(self.backup)
        self.run_backup()
        self.assertEqual(before, sort.file_manifest(self.backup))
        old = self.legacy()
        retire.retire(self.preview())
        self.assertFalse(old.exists())
        self.assertEqual(before, sort.file_manifest(self.backup))

    def test_duplicate_hashes_cannot_explain_two_missing_names_with_one_file(self):
        a = self.album / 'Disc 2'
        a.mkdir()
        (a / self.track.name).write_bytes(self.track.read_bytes())
        self.run_backup()
        self.track.rename(self.album / 'Title.flac')
        (a / self.track.name).unlink()
        output = self.run_backup()
        self.assertEqual(output.count('No exact match in this album'), 1)
        retained, = (self.backup / backup.RETAINED).rglob('*.zip')
        self.assertEqual(len(sort.zip_manifest(retained)), 4)
        with redirect_stdout(StringIO()) as output:
            retire.retire()
        self.assertNotIn('--discard-history', output.getvalue())
        self.assertTrue(retained.is_file())

    def test_retained_album_offered_only_when_the_same_album_covers_it(self):
        extra = self.album / 'Second.flac'
        extra.write_bytes(b'only copy')
        self.run_backup()
        extra.unlink()
        self.run_backup()
        old, = (self.backup / backup.RETAINED).rglob('*.zip')
        (self.album / 'Renamed.flac').write_bytes(b'only copy')
        self.run_backup()
        token = self.preview()
        self.assertTrue(old.exists())
        retire.retire(token)
        self.assertFalse(old.exists())
        self.assertEqual(retire._readback(self.backup, self.library), sort.file_manifest(self.library))


    def test_conflict_preservation_rolls_back_on_failed_publication(self):
        self.run_backup()
        before = self.path.read_bytes()
        self.track.unlink()
        rename = layout.rename_noreplace
        def fail_once(source, target):
            if source.suffix == '.tmp':
                raise OSError('simulated interrupted publication')
            return rename(source, target)
        with patch.object(layout, 'rename_noreplace', fail_once), self.assertRaises(OSError):
            self.run_backup()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.backup.rglob('*.zip')), [self.path])
        self.assertFalse(list(self.backup.rglob('*.tmp')))

    def test_bad_album_is_reported_after_other_albums_and_blocks_retirement(self):
        self.run_backup()
        old = self.legacy()
        self.path.write_bytes(b'unknown file')
        other = self.library / 'Zed' / 'Another'
        other.mkdir(parents=True)
        (other / 'Second.flac').write_bytes(b'music')
        with self.assertRaises(zipfile.BadZipFile):
            self.run_backup()
        self.assertIn('Verified 1 of 2 ZIPs', self.output.getvalue())
        self.assertTrue((self.backup / 'Library/Zed/Another.zip').exists())
        self.assertEqual(self.path.read_bytes(), b'unknown file')
        with self.assertRaises(zipfile.BadZipFile):
            retire.retire()
        self.assertTrue(old.exists())

    def test_fresh_default_library_only_level_nine_incremental(self):
        (self.inbox / 'unreviewed.mp3').write_bytes(b'not ready')
        self.track_path()
        other = self.library / 'Other/Album'
        other.mkdir(parents=True)
        (other / 'track.mp3').write_bytes(b'other')
        self.assertTrue(mixie._import_first_enabled())
        self.run_backup()
        with zipfile.ZipFile(self.path) as saved:
            self.assertTrue(all(i.compress_type == zipfile.ZIP_DEFLATED for i in saved.infolist()))
            self.assertEqual(saved.read('Disc 1/Song.flac'), self.track.read_bytes())
            self.assertEqual(set(saved.namelist()), {backup.MANIFEST, 'Disc 1/Song.flac', 'cover.jpg'})
        self.assertLess(self.path.stat().st_size, 2000)
        files = list(self.backup.rglob('*.*'))
        self.assertEqual(set(files), {self.path, self.backup / 'Library/Other/Album.zip'})
        before = {p: backup._stamp(p) for p in files}
        self.run_backup()
        self.assertEqual(before, {p: backup._stamp(p) for p in files})
        self.track.write_bytes(b'edited')
        self.run_backup()
        self.assertEqual([self.path], [p for p in files if before[p] != backup._stamp(p)])
        self.assertEqual(set(files), set(self.backup.rglob('*.*')))
        self.assertFalse(any(p.is_file() and p.suffix != '.json' for p in self.state.rglob('*')))
        self.assertEqual([], layout.audit(self.backup, deep=True)['unbound_zips'])

    def test_partial_write_low_space_and_unrecognized_zip_preserve_existing(self):
        self.run_backup()
        old = self.path.read_bytes()
        self.track.write_bytes(b'edited')
        with patch.object(backup.progress, 'write_member', side_effect=OSError('full')), self.assertRaises(OSError):
            self.run_backup()
        with patch.object(backup.shutil, 'disk_usage', return_value=type('Disk', (), {'free': 1})), \
             self.assertRaisesRegex(RuntimeError, 'Insufficient space'):
            self.run_backup()
        self.assertEqual(old, self.path.read_bytes())
        self.assertEqual([self.path], list(self.path.parent.iterdir()))
        with zipfile.ZipFile(self.path, 'w') as z:
            z.writestr('private', b'keep')
        with self.assertRaises(ValueError):
            self.run_backup()
        with zipfile.ZipFile(self.path) as z:
            self.assertEqual(z.read('private'), b'keep')

    def test_no_symlinks_or_cross_root_backups(self):
        (self.album / 'link').symlink_to(self.inbox)
        with self.assertRaises(ValueError):
            self.run_backup()
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            final._write_zip('Originals', 'Artist', 'Album', {}, {})
        with self.assertRaises(ValueError):
            backup.publish(self.backup, 'Artist', 'Album', {'source': (self.track_path(), 'a'*64)})

    def test_retired_entry_points_cannot_write_backup_copies(self):
        import archive
        with self.assertRaises(RuntimeError):
            archive.create_verified_zip(self.library, 'MusicLibrary')
        with self.assertRaises(RuntimeError):
            archive.update_original_downloads_archive()
        with self.assertRaises(RuntimeError):
            archive.backup_staged_import({})
        with self.assertRaises(RuntimeError):
            shared.ensure_archive(self.backup, {})
        with self.assertRaises(ValueError):
            backup.publish(self.script / 'other', 'Artist', 'Album',
                           {'Disc 1/Song.flac': (self.track, sort.file_checksum(self.track).hex())})
        self.assertFalse((self.script / 'other').exists())
        self.assertFalse(self.state.exists())

    def legacy(self):
        folder = self.state / 'library-snapshots'
        folder.mkdir()
        inventory = sort.file_manifest(self.library)
        path = folder / ('MusicLibrary-' + retire._id(inventory)[:16] + '.zip')
        with zipfile.ZipFile(path, 'w') as saved:
            for name in inventory:
                saved.write(self.library / name, name)
        return path

    def preview(self):
        with redirect_stdout(StringIO()) as output:
            retire.retire()
        return re.search(r'--discard-history ([0-9a-f]{20})', output.getvalue())[1]

    def test_cleanup_readback_and_preview_protect_latest_backup_live_music_and_unknown_files(self):
        self.run_backup()
        old = self.legacy()
        note = old.parent / 'user.zip'
        note.write_bytes(b'notes')
        original = self.track.read_bytes()
        token = self.preview()
        self.assertTrue(old.exists())
        self.track.write_bytes(b'changed')
        with self.assertRaises(RuntimeError):
            retire.retire(token)
        self.assertTrue(old.exists())
        self.track.write_bytes(original)
        with self.assertRaisesRegex(RuntimeError, 'Preview changed'):
            retire.retire('0'*20)
        self.assertTrue(old.exists())
        retire.retire(self.preview())
        self.assertFalse(old.exists())
        self.assertEqual(note.read_bytes(), b'notes')
        self.assertEqual(original, self.track.read_bytes())
        self.assertTrue(self.path.is_file())

    def test_retire_recognized_original_and_stage_snapshot_only_on_explicit_apply(self):
        self.run_backup()
        payload = {'old.flac': self.track.read_bytes()}
        hashes = {k: hashlib.sha256(v).hexdigest() for k, v in payload.items()}
        record = {'import_name': 'source', 'files': hashes}
        folder = self.state / 'source-snapshots' / (hashlib.sha256(b'source').hexdigest()[:12] + '-' + retire._id(record)[:20])
        (folder / 'original').mkdir(parents=True)
        (folder / 'manifest.json').write_text(json.dumps(record))
        (folder / 'original/old.flac').write_bytes(payload['old.flac'])
        desc = dict(version=1, type='shared_original_delivery', source_kind='directory',
                    payload_sha256=hashes, sha256={'files/old.flac': hashes['old.flac']})
        ident = hashlib.sha256(shared._json(desc)).hexdigest()
        path = self.backup / 'Originals/Artist' / ('source--' + ident[:16] + '.zip')
        path.parent.mkdir(parents=True)
        with zipfile.ZipFile(path, 'w') as saved:
            saved.writestr(shared.MANIFEST_NAME, shared._json(desc))
            saved.writestr('files/old.flac', payload['old.flac'])
        token = self.preview()
        self.assertTrue(path.exists() and folder.exists())
        retire.retire(token)
        self.assertFalse(path.exists() or folder.exists())
        self.assertTrue(self.path.is_file())

    def test_second_preview_keeps_retest_snapshot_while_receipt_needs_it(self):
        self.run_backup()
        old = self.legacy()
        key = 'd' * 24
        folder = self.script / '.mixie-retest-sessions' / key
        folder.mkdir(parents=True)
        doc = folder / 'session.json'
        doc.write_text(json.dumps(dict(session=key, state='ready', snapshot=str(old),
                                       rollback_retired=True)))
        state = final._state()
        final._write({**state, 'completed': {'receipt': {'library_retest': key}}})
        with redirect_stdout(StringIO()) as output:
            retire.retire()
        self.assertNotIn('--discard-history', output.getvalue())
        self.assertTrue(old.exists())
        final._write(state)
        retire.retire(self.preview())
        self.assertFalse(old.exists())
        self.assertTrue(json.loads(doc.read_text())['library_only'])

    def test_in_progress_and_corrupt_backups_block_retirement(self):
        self.run_backup()
        old = self.legacy()
        token = self.preview()
        state = final._state()
        final._write({**state, 'active': {'id': 'in progress'}})
        with self.assertRaises(RuntimeError):
            retire.retire(token)
        final._write(state)
        self.path.write_bytes(b'damaged')
        with self.assertRaises(zipfile.BadZipFile):
            retire.retire(token)
        self.assertTrue(old.is_file())

    def test_exact_flac_samples_can_override_trailer_error_but_bad_checksum_cannot(self):
        path = make_audio(self.stage / 'sample.flac')
        path.write_bytes(path.read_bytes() + b'TAG' + bytes(125))
        self.assertTrue(audio._verified_flac_samples(path))
        self.assertTrue(audio.validate_audio(path)[0])
        data = bytearray(path.read_bytes())
        self.assertEqual(data[:4], b'fLaC')
        data[26] ^= 1
        path.write_bytes(data)
        self.assertFalse(audio._verified_flac_samples(path))
        data[26:42] = bytes(16)
        path.write_bytes(data)
        self.assertFalse(audio._verified_flac_samples(path))

    def test_flac_with_id3_header_and_trailer_stays_readable(self):
        from io import BytesIO
        from media.streams import open_audio, flac_digest
        from mutagen.flac import FLAC
        from ingest.duplicates import _decoded_signature
        path = make_audio(self.stage / 'id3.flac', title='Song')
        original = _decoded_signature(path)
        encoded = path.read_bytes()
        wrapped = b'ID3\x04\x00\x00\x00\x00\x00\x00' + encoded + b'TAG' + bytes(125)
        path.write_bytes(wrapped)
        self.assertIsInstance(open_audio(BytesIO(wrapped)), FLAC)
        self.assertEqual(tag.read_track_metadata(path)['title'], ('Song',))
        self.assertEqual(flac_digest(BytesIO(wrapped)), flac_digest(BytesIO(wrapped[10:])))
        self.assertEqual(_decoded_signature(path), original)
        self.assertEqual(path.read_bytes(), wrapped)

    def test_album_total_only_replaced_with_complete_disc_sequences(self):
        for sizes in ((12, 6), (11, 5), (15, 15, 14)):
            rows = [metadata_record(self.stage / f'{d}-{n}.flac', disc_number=(str(d),),
                     disc_total=(str(len(sizes)),), track_number=(str(n),), track_total=(str(sum(sizes)),))
                    for d, count in enumerate(sizes, 1) for n in range(1, count+1)]
            _, partial, totals, fixes = librarian._coverage({'album': 'Album'}, rows, True)
            self.assertFalse(partial)
            self.assertEqual(totals['track_totals'], {str(d): n for d, n in enumerate(sizes, 1)})
            self.assertEqual(len(fixes), len(rows))
            self.assertFalse(tag.complete_disc_sizes([{**rows[0], 'track_number': ('1', '7')}, *rows[1:]]))
            self.assertFalse(tag.complete_disc_sizes(rows[1:]))
            self.assertFalse(tag.complete_disc_sizes(rows + [rows[0]]))
            self.assertFalse(tag.complete_disc_sizes([{**rows[0], 'disc_number': ()}, *rows[1:]]))
