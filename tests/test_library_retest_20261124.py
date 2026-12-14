"""End-to-end disposable tests for the opt-in Library Retest workflow."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0, str(SRC))
import archive
import legacy_archive
import mixie_finalizer as finalizer
import mixie_retest as retest
import mixie_shared_originals as shared
import sort


class LibraryRetestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mixie-retest-unit-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'Scrubber'
        self.root.mkdir()
        self.backup = self.root / '.backups'
        self.backup.mkdir()
        self.inbox = self.root / 'Inbox'
        self.inbox.mkdir()
        self.stage = self.root / '.staging'
        self.stage.mkdir()
        self.library = Path(self.temp.name) / 'Music Library'
        self.library.mkdir()
        self.song = self.library / 'Artist' / 'Album' / 'song.mp3'
        self.song.parent.mkdir(parents=True)
        self.song.write_bytes(b'tagged music for library')
        self.library_sha = hashlib.sha256(self.song.read_bytes()).hexdigest()
        self.original = self.inbox / 'original.mp3'
        self.original.write_bytes(b'untouched original recording')
        self.original_sha = hashlib.sha256(self.original.read_bytes()).hexdigest()
        self.source = {'name': 'original--mixie-unit', 'source_name': 'original.mp3',
                       'source_kind': 'file', 'source_hashes': {'original.mp3': self.original_sha},
                       'stage_hashes': {'original.mp3': self.original_sha},
                       'source': str(self.original), 'stage': str(self.stage / 'original--mixie-unit'),
                       'provenance': {}}
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.multiple(
            retest, ROOT=self.root, BACKUP=self.backup,
            MARKER=self.root / '.mixie-retest-in-progress.json',
            SESSIONS=self.backup / 'RetestSessions'))
        self.patches.enter_context(patch.multiple(
            sort, inbox_folder=str(self.inbox), music_library_folder=str(self.library),
            staging_folder=str(self.stage)))
        self.patches.enter_context(patch.object(archive, 'backup_folder', self.backup))
        self.patches.enter_context(patch.object(retest, 'archive', legacy_archive))
        # The production finalizer verifies detailed matching receipts; these
        # synthetic album records need only represent that already-proven layer.
        self.patches.enter_context(patch.object(finalizer, '_validate_archives', lambda row: None))
        record = shared._legacy_delivery(self.backup, self.source)
        self.original.unlink()
        fp = 'a' * 64
        row = {'fingerprint': fp, 'library_root': str(self.song.parent),
               'library_hashes': {'song.mp3': self.library_sha},
               'sources': [self.source],
               'originals': {'format': 'shared_originals_v1',
                             'deliveries': {self.source['name']: {'archive': record}}}}
        finalizer._write({'version': 1, 'active': None, 'completed': {}, 'finalized': {fp: row}})
        (self.root / '.verified_imports.json').write_text(json.dumps({'version': 1, 'entries': {'before': 'saved'}}))
        (self.root / '.needs_review.json').write_text(json.dumps({'version': 1, 'issues': []}))
        self.provenance = self.root / '.staging-provenance'
        self.provenance.mkdir()
        (self.provenance / 'old.json').write_text('{"old": true}')

    def test_preflight_is_read_only_and_restores_real_original_bytes(self):
        before = self.song.read_bytes()
        preview = retest.preflight()
        self.assertEqual(preview['albums'], 1)
        self.assertFalse(self.original.exists())
        self.assertEqual(self.song.read_bytes(), before)
        session = retest._legacy_prepare(retest.CONFIRM)
        self.assertFalse((self.root / '.mixie-retest-in-progress.json').exists())
        self.assertFalse(self.song.exists())
        self.assertEqual(self.original.read_bytes(), b'untouched original recording')
        self.assertEqual((session / 'previous_library' / 'Artist' / 'Album' / 'song.mp3').read_bytes(), before)
        self.assertEqual((session / 'previous_provenance' / 'old.json').read_text(), '{"old": true}')
        self.assertEqual(json.loads((self.root / '.verified_imports.json').read_text())['entries'], {})
        self.assertEqual(json.loads((self.root / '.retired_reviews.json').read_text())['issues'], [])
        self.assertEqual(finalizer._state()['finalized'], {})
        self.assertTrue((session / 'session.json').exists())
        self.assertTrue(retest.sort.zip_manifest(next(self.backup.glob('MusicLibrary-*.zip'))))

    def test_zip_and_directory_sources_restore_untouched(self):
        zip_original = self.inbox / 'delivery.zip'
        with zipfile.ZipFile(zip_original, 'w') as data:
            data.writestr('disc/song.mp3', b'raw audio inside original ZIP')
        zip_hash = hashlib.sha256(zip_original.read_bytes()).hexdigest()
        zip_source = {'name': 'delivery--mixie-unit', 'source_name': zip_original.name,
                      'source_kind': 'zip', 'source_hashes': {zip_original.name: zip_hash},
                      'stage_hashes': {'disc/song.mp3': hashlib.sha256(b'raw audio inside original ZIP').hexdigest()},
                      'source': str(zip_original), 'stage': str(self.stage / 'delivery--mixie-unit'),
                      'provenance': {}}
        zip_record = shared._legacy_delivery(self.backup, zip_source)
        expected_zip = zip_original.read_bytes()
        zip_original.unlink()

        folder = self.inbox / 'Artist Originals'
        folder.mkdir()
        (folder / 'demo.mp3').write_bytes(b'original directory audio')
        dir_hash = hashlib.sha256(b'original directory audio').hexdigest()
        dir_source = {'name': 'folder--mixie-unit', 'source_name': folder.name,
                      'source_kind': 'directory', 'source_hashes': {'demo.mp3': dir_hash},
                      'stage_hashes': {'demo.mp3': dir_hash},
                      'source': str(folder), 'stage': str(self.stage / 'folder--mixie-unit'),
                      'provenance': {}}
        dir_record = shared._legacy_delivery(self.backup, dir_source)
        (folder / 'demo.mp3').unlink()
        folder.rmdir()
        state = finalizer._state()
        row = next(iter(state['finalized'].values()))
        row['sources'] += [zip_source, dir_source]
        row['originals']['deliveries'][zip_source['name']] = {'archive': zip_record}
        row['originals']['deliveries'][dir_source['name']] = {'archive': dir_record}
        finalizer._write(state)
        session = retest._legacy_prepare(retest.CONFIRM)
        self.assertEqual((self.inbox / 'delivery.zip').read_bytes(), expected_zip)
        self.assertEqual((self.inbox / 'Artist Originals' / 'demo.mp3').read_bytes(), b'original directory audio')
        self.assertTrue((session / 'previous_library').is_dir())

    def test_confirmation_refuses_changes(self):
        with self.assertRaisesRegex(RuntimeError, 'exact explicit'):
            retest._legacy_prepare('yes')
        self.assertTrue(self.song.exists())
        self.assertFalse(self.original.exists())

    def test_nonfinalized_extra_music_blocks_retest(self):
        (self.library / 'unmanaged.mp3').write_bytes(b'not yet accounted for')
        with self.assertRaisesRegex(RuntimeError, 'unmanaged=1'):
            retest.preflight()
        self.assertTrue(self.song.exists())
        self.assertFalse(self.original.exists())

    def test_existing_inbox_and_pending_staging_block_retest(self):
        self.original.write_bytes(b'new unexpected download')
        with self.assertRaisesRegex(RuntimeError, 'must be empty'):
            retest.preflight()
        self.original.unlink()
        (self.stage / 'unfinished').mkdir()
        with self.assertRaisesRegex(RuntimeError, 'must be empty'):
            retest.preflight()
        self.assertTrue(self.song.exists())

    def test_interrupted_marker_blocks_direct_inbox_staging(self):
        (self.root / '.mixie-retest-in-progress.json').write_text('{"phase":"restoring_sources"}')
        with patch.object(sort, 'script_folder', str(self.root)):
            with self.assertRaisesRegex(RuntimeError, 'retest recovery'):
                sort._sort_inbox_locked()

    def test_missing_original_object_blocks_retest(self):
        object_zip = next((self.backup / 'Originals' / 'Shared' / 'sha256').rglob('*.zip'))
        object_zip.unlink()
        with self.assertRaises((RuntimeError, ValueError, OSError)):
            retest.preflight()
        self.assertTrue(self.song.exists())

    def test_interrupted_receipt_reset_can_restore_previous_state_and_library(self):
        old_writer = sort._atomic_json
        failed = {'value': False}
        def interrupt(path, record):
            if Path(path) == self.root / '.verified_imports.json' and not failed['value']:
                failed['value'] = True
                raise OSError('synthetic interrupted commit')
            return old_writer(path, record)
        with patch.object(sort, '_atomic_json', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'synthetic interrupted'):
                retest._legacy_prepare(retest.CONFIRM)
        self.assertTrue((self.root / '.mixie-retest-in-progress.json').exists())
        self.assertFalse(self.song.exists())
        self.assertTrue(self.original.exists())
        retest.undo_interrupted('UNDO INTERRUPTED RETEST')
        self.assertTrue(self.song.exists())
        self.assertFalse(self.original.exists())
        self.assertEqual(json.loads((self.root / '.verified_imports.json').read_text())['entries'], {'before': 'saved'})
        self.assertTrue((self.provenance / 'old.json').exists())
        self.assertFalse((self.root / '.mixie-retest-in-progress.json').exists())
        recovered = next((self.backup / 'RetestSessions').glob('*/recovered_inbox/original.mp3'))
        self.assertEqual(recovered.read_bytes(), b'untouched original recording')


if __name__ == '__main__':
    unittest.main()


class LibraryDerivedRetestTests(unittest.TestCase):
    """The derived-input retest must NOT require historical Originals evidence."""
    setUp = LibraryRetestTests.setUp

    def _drop_old_original_evidence(self):
        finalizer._write({'version': 1, 'active': None, 'completed': {}, 'finalized': {}})
        # Original archive indexes are deliberately irrelevant for this mode.
        (self.backup / 'Originals').rename(self.backup / 'OfflineOriginals')

    def test_library_copy_mode_does_not_require_finalization_or_original_archives(self):
        self._drop_old_original_evidence()
        before = self.song.read_bytes()
        plan = retest.preflight_library()
        self.assertEqual(plan['albums'], 1)
        self.assertFalse(plan['archive_path'].exists())
        self.assertTrue(self.song.exists())
        session = retest._legacy_prepare(retest.CONFIRM, mode='library_copy')
        snapshots = list((self.backup / 'Library').glob('FullLibrary-*.zip'))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(sort.zip_manifest(snapshots[0]), {'Artist/Album/song.mp3': self.library_sha})
        self.assertFalse(self.song.exists())
        self.assertEqual((session / 'previous_library' / 'Artist/Album/song.mp3').read_bytes(), before)
        restored = [entry for entry in self.inbox.iterdir() if entry.is_dir()]
        self.assertEqual(len(restored), 1)
        self.assertIn('--retest-', restored[0].name)
        self.assertEqual((restored[0] / 'song.mp3').read_bytes(), before)
        self.assertFalse(self.original.exists())
        self.assertTrue((self.backup / 'OfflineOriginals').exists())
        self.assertEqual(json.loads((self.root / '.verified_imports.json').read_text())['entries'], {})
        self.assertFalse((self.root / '.mixie-retest-in-progress.json').exists())

    def test_library_copy_mode_refuses_outside_album_tree(self):
        self._drop_old_original_evidence()
        (self.library / 'unmanaged.mp3').write_bytes(b'not in any album')
        with self.assertRaisesRegex(RuntimeError, 'outside Artist/Album'):
            retest.preflight_library()
        self.assertTrue(self.song.exists())
        self.assertFalse((self.backup / 'Library').exists())

    def test_library_copy_interrupted_reset_is_reversible(self):
        self._drop_old_original_evidence()
        original_writer = sort._atomic_json
        raised = {'value': False}
        def fail_once(path, record):
            if Path(path) == self.root / '.verified_imports.json' and not raised['value']:
                raised['value'] = True
                raise OSError('synthetic library test interruption')
            return original_writer(path, record)
        with patch.object(sort, '_atomic_json', side_effect=fail_once):
            with self.assertRaisesRegex(OSError, 'synthetic library'):
                retest._legacy_prepare(retest.CONFIRM, mode='library_copy')
        self.assertTrue((self.root / '.mixie-retest-in-progress.json').exists())
        retest.undo_interrupted('UNDO INTERRUPTED RETEST')
        self.assertEqual(self.song.read_bytes(), b'tagged music for library')
        self.assertFalse((self.root / '.mixie-retest-in-progress.json').exists())
        archived = list((self.backup / 'Library').glob('FullLibrary-*.zip'))
        self.assertEqual(len(archived), 1)

    def test_library_copy_mode_requires_empty_inbox_and_no_open_reviews(self):
        self._drop_old_original_evidence()
        self.original.write_bytes(b'other unmatched download')
        with self.assertRaisesRegex(RuntimeError, 'empty'):
            retest.preflight_library()
        self.original.unlink()
        (self.root / '.needs_review.json').write_text(json.dumps({'version': 1, 'issues': [{'id': 'open'}]}))
        with self.assertRaisesRegex(RuntimeError, 'pending'):
            retest.preflight_library()

    def test_library_copy_groups_multiple_albums_and_artwork(self):
        self._drop_old_original_evidence()
        another = self.library / 'Artist 2' / 'Another Album' / 'cover.png'
        another.parent.mkdir(parents=True)
        another.write_bytes(b'example cover')
        plan = retest.preflight_library()
        self.assertEqual(plan['albums'], 2)
        self.assertEqual(len(plan['originals']), 2)
        session = retest._legacy_prepare(retest.CONFIRM, mode='library_copy')
        restored = {item.name: item for item in self.inbox.iterdir() if item.is_dir()}
        self.assertEqual(len(restored), 2)
        self.assertTrue(any((item / 'cover.png').exists() for item in restored.values()))
        self.assertEqual((session / 'previous_library' / 'Artist 2/Another Album/cover.png').read_bytes(), b'example cover')

    def test_library_copy_requires_exact_confirmation(self):
        self._drop_old_original_evidence()
        with self.assertRaisesRegex(RuntimeError, 'exact explicit'):
            retest._legacy_prepare('confirm', mode='library_copy')
        self.assertTrue(self.song.exists())


class ExistingInboxRetestTests(unittest.TestCase):
    """Reset relies on a verified Library ZIP, not historical Originals ledgers."""
    setUp = LibraryRetestTests.setUp

    def test_populated_inbox_mode_preserves_originals_and_ignores_missing_finalization(self):
        finalizer._write({'version': 1, 'active': None, 'completed': {}, 'finalized': {}})
        self.original.write_bytes(b'redownloaded original with unchanged audio')
        before = self.original.read_bytes()
        preview = retest.preflight_library(use_existing_inbox=True)
        self.assertEqual(preview['mode'], 'existing_inbox')
        self.assertEqual(preview['download_bytes'], 0)
        self.assertEqual(preview['inbox_hashes'], {'original.mp3': hashlib.sha256(before).hexdigest()})
        session = retest._legacy_prepare(retest.CONFIRM, mode='existing_inbox')
        self.assertEqual(self.original.read_bytes(), before)
        self.assertFalse(self.song.exists())
        self.assertEqual((session / 'previous_library' / 'Artist/Album/song.mp3').read_bytes(),
                         b'tagged music for library')
        self.assertEqual(sort.zip_manifest(next((self.backup / 'Library').glob('FullLibrary-*.zip'))),
                         {'Artist/Album/song.mp3': self.library_sha})
        self.assertEqual(finalizer._state()['finalized'], {})
        self.assertFalse((self.root / '.mixie-retest-in-progress.json').exists())

    def test_empty_inbox_stops_without_creating_zip(self):
        finalizer._write({'version': 1, 'active': None, 'completed': {}, 'finalized': {}})
        with self.assertRaisesRegex(RuntimeError, 'Inbox is empty'):
            retest.preflight_library(use_existing_inbox=True)
        self.assertEqual(self.song.read_bytes(), b'tagged music for library')

    def test_inbox_symlink_refused(self):
        finalizer._write({'version': 1, 'active': None, 'completed': {}, 'finalized': {}})
        (self.inbox / 'malicious').symlink_to(self.song)
        with self.assertRaises((ValueError, RuntimeError)):
            retest.preflight_library(use_existing_inbox=True)
        self.assertTrue(self.song.exists())

    def test_existing_inbox_interrupted_can_restore_library_without_removing_downloads(self):
        finalizer._write({'version': 1, 'active': None, 'completed': {}, 'finalized': {}})
        self.original.write_bytes(b'original to preserve')
        previous = self.original.read_bytes()
        writer = sort._atomic_json
        once = {'failed': False}
        def fail(path, row):
            if Path(path) == self.root / '.verified_imports.json' and not once['failed']:
                once['failed'] = True
                raise OSError('interrupted existing Inbox mode')
            return writer(path, row)
        with patch.object(sort, '_atomic_json', side_effect=fail):
            with self.assertRaisesRegex(OSError, 'interrupted existing Inbox'):
                retest._legacy_prepare(retest.CONFIRM, mode='existing_inbox')
        retest.undo_interrupted('UNDO INTERRUPTED RETEST')
        self.assertEqual(self.song.read_bytes(), b'tagged music for library')
        self.assertEqual(self.original.read_bytes(), previous)

