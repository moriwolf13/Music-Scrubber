"""Exercise the old retest and original-delivery shapes without real files."""
from contextlib import redirect_stdout
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import shutil
from unittest.mock import patch
import zipfile

from mutagen import File

import mixie
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_shared_originals as shared
from backups import library, retirement
from backups.migration import Migration
from media.streams import mp3_digest
from support import WorkspaceCase, make_audio
import sort


class ArchiveMigration(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.track = make_audio(self.library/'Group/Album/Song.flac', artist='Group', title='Song')
        self.state = layout.state(self.backup)
        self.session = self.script / '.mixie-retest-sessions' / ('7'*24)
        self.previous = self.session/'trees/library/previous'
        self.parked = self.session/'trees/provenance/previous'
        self.doc = self.session/'session.json'
        self.run_cmd('--backup-library')

    def run_cmd(self, *args):
        with patch.object(mixie.sys, 'argv', ['mixie.py', *args]), redirect_stdout(StringIO()):
            return mixie.main()

    def prepare(self):
        shutil.copytree(self.library, self.previous)
        self.parked.mkdir(parents=True)
        hashes = sort.file_manifest(self.library)
        archive = self.state/'library-snapshots'/('FullLibrary-'+retirement._id(hashes)[:20]+'.zip')
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, 'w') as z:
            for name in hashes:
                z.write(self.library/name, name)
        self.doc.write_text(json.dumps(dict(session=self.session.name, state='ready', hashes=hashes,
            snapshot=str(archive), items={k:dict(present=True) for k in ('library','provenance')})))
        return archive

    def add_original(self, name, payload):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, 'w') as z:
            z.writestr(name, payload)
        raw = buffer.getvalue()
        desc = dict(version=1, type='shared_original_delivery', source_kind='zip',
                    payload_sha256={name:hashlib.sha256(payload).hexdigest()},
                    sha256={'original.zip':hashlib.sha256(raw).hexdigest()})
        ident = hashlib.sha256(shared._json(desc)).hexdigest()
        path = self.backup / 'Originals/Caravan Palace' / ('Caravan Palace--' + ident[:16] + '.zip')
        path.parent.mkdir(parents=True)
        with zipfile.ZipFile(path, 'w') as saved:
            saved.writestr(shared.MANIFEST_NAME, shared._json(desc))
            saved.writestr('original.zip', raw)
        return path

    def test_snapshot_survives_until_approved_stale_rejected_and_unknowns_kept(self):
        archive = self.prepare()
        extra = self.parked/'sample.bin'
        extra.write_bytes(b'personal notes')
        plan = self.run_cmd('--migrate-backups')
        self.assertTrue(archive.exists())
        self.assertGreater(plan.eligible, 0)
        history, = (self.script / '.mixie_logs/gui-runs').glob('MIXIE_migration_*.txt')
        self.assertIn('Action · preview', history.read_text())
        self.assertIn('provenance/sample.bin · no verified replacement', history.read_text())
        self.assertNotIn(plan.token, history.read_text())
        (self.parked/'new.flac').write_bytes(b'unique music')
        with self.assertRaisesRegex(RuntimeError, 'preview changed'):
            self.run_cmd('--migrate-backups', '--finish', plan.token)
        self.assertFalse(layout.read(self.doc).get('rollback_retired'))
        plan = self.run_cmd('--migrate-backups')
        self.run_cmd('--migrate-backups', '--finish', plan.token)
        self.assertTrue(layout.read(self.doc)['rollback_retired'])
        self.assertTrue(layout.read(self.doc)['library_only'])
        self.assertFalse(archive.exists() or self.previous.exists())
        self.assertEqual(extra.read_bytes(), b'personal notes')
        self.assertTrue((self.parked/'new.flac').exists())
        self.assertEqual(self.run_cmd('--migrate-backups').eligible, 0)
        self.assertEqual(retirement._readback(self.backup, self.library), sort.file_manifest(self.library))

    def test_recovery_only_copies_the_selected_audio_and_inbox_never_counts_as_backup(self):
        archive = self.prepare()
        song = self.parked/'Panic/Dramophone.flac'
        song.parent.mkdir()
        song.write_bytes(b'other recording')
        other = self.add_original('Another/Song.mp3', b'also missing')
        plan = self.run_cmd('--migrate-backups')
        self.assertEqual(len(plan.tracks), 2)
        result = self.run_cmd('--migrate-backups','--recover',plan.token,'1')
        self.assertIn('Copied 1',result.summary)
        recovered, = self.inbox.rglob('*.mp3')
        self.assertEqual(recovered.read_bytes(), b'also missing')
        self.assertTrue(other.exists() and archive.exists() and song.exists())
        self.assertFalse(list(self.inbox.rglob('*.flac')))
        with self.assertRaises(ValueError):
            self.run_cmd('--migrate-backups','--recover',plan.token,'1')
        self.run_cmd('--migrate-backups','--finish',plan.token)
        self.assertTrue(other.exists() and song.exists())

    def test_retest_with_active_dependency_keeps_snapshot(self):
        archive = self.prepare()
        state = final._state()
        final._write(dict(state, completed={'unknown':{'library_retest': self.session.name}}))
        plan = self.run_cmd('--migrate-backups')
        self.run_cmd('--migrate-backups','--finish',plan.token)
        self.assertTrue(archive.exists())
        self.assertFalse(layout.read(self.doc).get('library_only'))
        self.assertEqual(self.run_cmd('--migrate-backups').eligible, 0)

    def test_pinned_snapshot_is_visible_ahead_of_long_protected_list(self):
        archive = self.prepare()
        for i in range(20):
            (self.parked/f'asset-{i}.bin').write_bytes(b'no replacement')
        state = final._state()
        state['completed']['old'] = {'library_retest':self.session.name}
        final._write(state)
        plan = self.run_cmd('--migrate-backups')
        self.assertIn(archive.name, plan.summary)
        self.assertIn('active restore or receipt dependency', plan.summary)
        self.assertIn('further protected items', plan.summary)
        self.assertIn('Earlier cleanup', retirement.retest_summary(state, None, self.library))
        self.assertEqual(final._state(), state)
        self.assertTrue(archive.is_file())

    def test_unlisted_zip_in_parked_library_is_preserved_even_if_tracks_match(self):
        self.prepare()
        extra = self.previous / 'manual.zip'
        with zipfile.ZipFile(extra, 'w') as z:
            z.write(self.track, self.track.name)
        plan = self.run_cmd('--migrate-backups')
        self.run_cmd('--migrate-backups', '--finish', plan.token)
        self.assertTrue(extra.is_file())

    def test_malformed_retest_and_symlinks_do_not_authorize_cleanup(self):
        archive = self.prepare()
        stranger = self.parked/'target'
        stranger.symlink_to(self.track)
        with self.assertRaises((ValueError, RuntimeError)):
            self.run_cmd('--migrate-backups')
        stranger.unlink()
        data = layout.read(self.doc)
        data['state'] = 'preparing'
        sort._atomic_json(self.doc, data)
        with self.assertRaises(RuntimeError):
            self.run_cmd('--migrate-backups')
        self.assertTrue(self.track.exists() and archive.exists())

    def test_mp3_tag_changes_match_but_packet_change_or_unknown_trailer_does_not(self):
        file = make_audio(self.track.with_suffix('.mp3'), artist='Group', title='Original')
        original = file.read_bytes()
        archive = self.add_original('Original.mp3', original)
        tag = File(file, easy=True)
        tag['title'] = ['Corrected title']
        tag.save()
        self.assertNotEqual(original, file.read_bytes())
        frames = mp3_digest(BytesIO(original))
        self.assertTrue(frames)
        self.assertEqual(frames, mp3_digest(BytesIO(file.read_bytes())))
        self.assertIsNone(mp3_digest(BytesIO(original + b'unexpected')))
        self.run_cmd('--backup-library')
        plan = self.run_cmd('--migrate-backups')
        self.assertEqual(plan.tracks, [])
        self.assertGreater(plan.eligible, 0)
        changed = bytearray(file.read_bytes())
        changed[-6] ^= 1
        file.write_bytes(changed)
        self.run_cmd('--backup-library')
        self.assertEqual(len(self.run_cmd('--migrate-backups').tracks), 1)
        with self.assertRaises(RuntimeError):
            self.run_cmd('--migrate-backups','--finish',plan.token)
        self.assertTrue(archive.exists())
