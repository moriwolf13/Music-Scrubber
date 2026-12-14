"""Disposable music player and a replacement SD card."""
from dataclasses import replace
from unittest.mock import patch
import zipfile

from support import WorkspaceCase, make_audio
from sync import devices, snapshots, planner, transfer


class CardBackup(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.card = self.root / 'Player'
        self.music = self.card / 'Music'
        self.blank = self.root / 'New'
        for folder in (self.music, self.card/'.rockbox', self.card/'.trash', self.blank):
            folder.mkdir(parents=True)
        self.dev = devices.identify(self.music)
        self.opts = devices.Options(device_backup='Manual', backup_root=str(self.card),
                                    reserve=1, unit='MiB')
        (self.music/'song.flac').write_bytes(b'song')
        (self.music/'cover.jpg').write_bytes(b'cover')
        (self.music/'set.m3u8').write_text('song.flac')
        (self.card/'.trash/old').write_bytes(b'trash')
        (self.card/'.rockbox/accidental.mp3').write_bytes(b'music')
        self.cfg = self.card/'.rockbox/config.cfg'
        self.cfg.write_bytes(b'settings')

    def saved(self):
        return snapshots.history(self.dev.key)

    def test_card_pairs_and_defaults_do_not_enable_another_card(self):
        data = devices.preferences()
        devices.remember(data, 'H2', self.dev, self.opts)
        card = data['profiles']['H2']['cards'][self.dev.volume]
        self.assertEqual(devices.card_backup(card, self.dev.mount)['device_backup'], 'Manual')
        data['defaults']['device_backup'] = 'Automatic'
        self.assertEqual(devices.profile_options(data).device_backup, 'Disabled')
        with self.assertRaises(ValueError):
            snapshots.backup(self.dev, replace(self.opts, backup_root=str(self.root)))
        with self.assertRaises(ValueError):
            snapshots.backup(self.dev, replace(self.opts, backup_root=str(self.blank)))
        self.assertFalse(self.saved())

    def test_two_copies_rotation_and_verified_restoration(self):
        snapshots.backup(self.dev, self.opts)
        first = self.saved()[0]
        self.assertEqual(set(snapshots.inspect(first)['files']), {'.rockbox/config.cfg', 'Music/set.m3u8'})
        self.assertIn('No changes', snapshots.backup(self.dev, self.opts))
        self.assertEqual(len(self.saved()), 1)
        for i in range(3):
            self.cfg.write_text(str(i))
            snapshots.backup(self.dev, self.opts)
        self.assertEqual(len(self.saved()), 2)
        self.assertFalse(first.exists())
        import mixie_archive_layout as layout
        self.assertEqual(layout.prepare_store(self.backup)['device_zips'], 2)
        plan = snapshots.preview_restore(self.saved()[0], devices.identify(self.blank))
        snapshots.restore(plan, plan.sizes, confirmed=True)
        self.assertEqual((self.blank/'.rockbox/config.cfg').read_text(), '2')
        self.assertFalse((self.blank/'Music/song.flac').exists())
        self.assertEqual((self.blank/'Music/set.m3u8').read_text(), 'song.flac')
        with self.assertRaises(ValueError):
            snapshots.restore(plan, plan.sizes, confirmed=True, replace=True)

    def test_selective_restore_requires_confirmation_for_existing_files(self):
        snapshots.backup(self.dev, self.opts)
        self.cfg.write_bytes(b'new')
        plan = snapshots.preview_restore(self.saved()[0], devices.identify(self.card))
        with self.assertRaises(ValueError):
            snapshots.restore(plan, ['.rockbox/config.cfg'], confirmed=True)
        snapshots.restore(plan, ['.rockbox/config.cfg'], confirmed=True, replace=True)
        self.assertEqual(self.cfg.read_bytes(), b'settings')

    def test_link_or_missing_files_or_corruption_preserves_history(self):
        snapshots.backup(self.dev, self.opts)
        original = self.saved()[0]
        self.cfg.unlink()
        with self.assertRaises(ValueError):
            snapshots.backup(self.dev, self.opts)
        self.cfg.symlink_to(self.music/'song.flac')
        with self.assertRaises(ValueError):
            snapshots.backup(self.dev, self.opts)
        self.cfg.unlink()
        self.cfg.write_bytes(b'ok')
        with zipfile.ZipFile(original, 'a') as out:
            out.writestr('../outside.cfg', b'no')
        with self.assertRaises(ValueError):
            snapshots.preview_restore(original, devices.identify(self.blank))
        self.assertFalse((self.root/'outside.cfg').exists())
        self.assertEqual(self.saved(), [original])

    def test_automatic_runs_before_music_and_disabled_never_reads_other_files(self):
        (self.music/'song.flac').unlink()
        make_audio(self.library/'1.flac', album='Album', artist='Alpha', title='One', tracknumber='1')
        with patch.object(snapshots, 'inventory', side_effect=AssertionError('disabled')):
            transfer.apply(planner.preview(self.music, replace(self.opts,device_backup='Disabled')))
        self.assertFalse(self.saved())
        opts = replace(self.opts, device_backup='Automatic')
        report = transfer.apply(planner.preview(self.music, opts))
        self.assertIn('verified', report.backup)
        self.cfg.unlink()
        make_audio(self.library/'2.flac', album='Album', artist='Alpha', title='Two', tracknumber='2')
        with self.assertRaises(ValueError):
            transfer.apply(planner.preview(self.music, opts))
        self.assertFalse((self.music/'Alpha/Album/Two.flac').exists())

    def test_allowlist_and_exclusions(self):
        (self.card/'.rockbox/cache.dat').write_bytes(b'ignored')
        snapshots.backup(self.dev, replace(self.opts, backup_include='.rockbox',
                                            backup_exclude='.rockbox/cache.dat'))
        self.assertEqual(list(snapshots.inspect(self.saved()[0])['files']), ['.rockbox/config.cfg'])
