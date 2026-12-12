"""Disconnected, disposable sync runs. All music is generated locally."""
from dataclasses import replace
import shutil

from mutagen import File
from mutagen.flac import Picture

import mixie_sync as sync
from mixie_sync_devices import Options, identify, profile_options, preferences, remember
from mixie_sync_files import checksum
from mixie_sync_transfer import Control, apply
from support import WorkspaceCase, make_audio, make_cover


class Sync(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.card = self.root / 'Player'
        self.music = self.card / 'Music'
        self.music.mkdir(parents=True)
        self.track = self.audio(self.library / 'Original' / 'Track.flac')
        self.target = self.music / 'Group' / 'Album' / 'Song.flac'
        self.opts = Options(reserve=1, unit='MiB')

    def audio(self, path, **overrides):
        values = dict(title='Song', album='Album', albumartist='Group', artist='Guest',
                      tracknumber='1', genre='Soul', date='2020')
        return make_audio(path, **{**values, **overrides})

    def plan(self, **changes):
        return sync.preview(self.music, replace(self.opts, **changes))

    def run_sync(self, **changes):
        report = apply(self.plan(**changes), confirmed=True)
        self.assertEqual(report.errors, [])
        return report

    def test_preview_read_only_repeat_and_device_changes(self):
        p = self.plan()
        self.assertFalse((self.script / '.mixie-sync').exists())
        self.assertFalse(list(self.music.iterdir()))
        self.assertGreater(apply(p).written, 0)
        self.assertEqual(checksum(self.track), checksum(self.target))
        self.assertFalse(self.plan().selection())
        self.assertEqual(self.run_sync(full=True).written, 0)
        song = File(self.target)
        song['genre'] = 'Device edit'
        song.save()
        p = self.plan()
        self.assertEqual([a.kind for a in p.actions], ['Replace'])
        self.assertFalse(p.selection())
        with self.assertRaises(ValueError):
            apply(p, {0})
        self.assertFalse(apply(p, {0}, confirmed=True).errors)
        self.assertEqual(File(self.target)['genre'], ['Soul'])

    def test_album_and_track_artist_independent_and_reorganize_without_copy(self):
        self.run_sync()
        before = self.target.stat().st_ino
        report = self.run_sync(folders=('Genre', 'Track artist', 'Album'), filename='artist_title',
                               filename_artist='Album artist')
        self.assertEqual(report.written, 0)
        self.assertEqual((self.music/'Soul/Guest/Album/Group - Song.flac').stat().st_ino, before)
        self.assertFalse(self.target.exists())

    def test_jpeg_device_art_and_omitted_disc_preserve_source_and_encoded_audio(self):
        f = File(self.track)
        f['discnumber'] = '1'
        f['disctotal'] = '1'
        pic = Picture()
        pic.mime, pic.data, pic.type = 'image/png', make_cover()['data'], 3
        f.add_picture(pic)
        f.save()
        before = checksum(self.track)
        self.run_sync(artwork='JPEG', external_cover=True)
        copy = File(self.target)
        self.assertEqual(copy.pictures[0].mime, 'image/jpeg')
        self.assertNotIn('discnumber', copy)
        self.assertTrue((self.target.parent/'cover.jpg').read_bytes().startswith(b'\xff\xd8'))
        self.assertEqual(checksum(self.track), before)
        self.assertEqual(self.run_sync(artwork='JPEG', external_cover=True, full=True).written, 0)
        self.run_sync(artwork='Remove')
        self.assertEqual(File(self.target).pictures, [])

    def test_disc_suffix_and_safe_untrusted_tags(self):
        a = File(self.track)
        a['discnumber'] = '1/2'
        a.save()
        self.audio(self.track.with_name('Other.flac'), discnumber='2/2')
        self.audio(self.track.with_name('Third.flac'), title='../escape', tracknumber='2')
        self.run_sync(discs='Combined')
        names = {p.name for p in self.target.parent.iterdir()}
        self.assertTrue({'Song (Disc 1).flac', 'Song (Disc 2).flac'} <= names)
        self.assertEqual(len(names), 3)

    def test_missing_album_excluded_but_missing_library_track_never_rediscovered(self):
        self.run_sync()
        self.target.unlink()
        p = self.plan()
        self.assertTrue(p.missing)
        self.assertFalse(p.selection())
        apply(p, {0})
        self.assertTrue(self.target.exists())
        self.audio(self.track.with_name('New.flac'), album='Other')
        self.track.unlink()
        self.assertFalse(self.run_sync().discovered)
        p = self.plan(mode='Mirror')
        self.assertIn('Mirror', [a.kind for a in p.actions])
        with self.assertRaises(ValueError):
            apply(p)
        self.run_sync(mode='Mirror')
        self.assertFalse(self.target.exists())

    def test_changed_device_copy_never_mirrored_and_empty_library_refused(self):
        self.run_sync()
        self.track.unlink()
        with self.assertRaises(ValueError):
            self.plan(mode='Mirror')
        self.audio(self.track.with_name('New.flac'), album='Other')
        self.target.write_bytes(b'This has changed')
        self.run_sync(mode='Mirror')
        self.assertTrue(self.target.exists())

    def test_unmanaged_file_is_not_claimed_for_mirror(self):
        self.target.parent.mkdir(parents=True)
        shutil.copyfile(self.track, self.target)
        self.run_sync()
        self.audio(self.track.with_name('New.flac'), album='Other')
        self.track.unlink()
        self.run_sync(mode='Mirror')
        self.assertTrue(self.target.exists())

    def test_discovery_only_within_music_and_no_duplicate_staging(self):
        single = self.audio(self.music/'Album'/'Song.flac', album='Song (Single)')
        self.audio(self.card/'outside.flac', album='Unrelated')
        self.audio(self.music/'.trash/old.flac', album='Trash')
        report = self.run_sync()
        self.assertEqual(len(report.discovered), 1)
        copied, = self.inbox.rglob('*.flac')
        self.assertEqual(checksum(copied), checksum(single))
        self.assertFalse(self.run_sync().discovered)
        copied.rename(self.stage/'pending.flac')
        self.assertFalse(self.run_sync().discovered)
        self.assertTrue(single.exists())

    def test_better_encode_is_submitted_for_evaluation(self):
        self.track.unlink()
        self.audio(self.track.with_suffix('.mp3'))
        self.audio(self.music/'Better.flac')
        plan = self.plan()
        self.assertIn('Upgrade', [x.kind for x in plan.actions])
        self.assertEqual(len(self.run_sync().discovered), 1)
        self.assertFalse(self.track.exists())

    def test_no_overwrite_on_unknown_collision_or_stale_preview(self):
        p = self.plan()
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b'other')
        with self.assertRaises(ValueError):
            apply(p)
        self.run_sync()
        self.assertEqual(self.target.read_bytes(), b'other')

    def test_trash_is_opt_in_exact_and_confirmed(self):
        waste = self.card/'.trash'
        file = waste/'sub/doc'
        file.parent.mkdir(parents=True)
        file.write_bytes(b'abc')
        self.run_sync(trash=str(waste))
        p = self.plan(trash=str(waste), empty_trash=True)
        with self.assertRaises(ValueError):
            apply(p)
        self.assertTrue(file.exists())
        with self.assertRaises(ValueError):
            self.plan(trash=str(self.music), empty_trash=True)
        (waste/'link').symlink_to(self.track)
        with self.assertRaises(ValueError):
            apply(p, confirmed=True)
        (waste/'link').unlink()
        self.run_sync(trash=str(waste), empty_trash=True)
        self.assertFalse(list(waste.iterdir()))
        self.assertTrue(self.track.exists())

    def test_unsafe_targets_and_read_only_scan(self):
        for bad in (self.library, self.inbox, self.script, self.root, self.stage):
            with self.assertRaises(ValueError):
                sync.preview(bad)
        (self.music/'trap').symlink_to(self.library)
        with self.assertRaises(ValueError):
            self.plan()

    def test_no_changes_on_reserve_failure(self):
        p = self.plan(reserve=800000)
        with self.assertRaises(ValueError):
            apply(p)
        self.assertFalse(self.target.exists())

    def test_stop_during_verification_and_resume(self):
        control = Control()
        def update(label, *_):
            if label == 'Verifying':
                control.stop()
        report = apply(self.plan(), control=control, progress=update)
        self.assertTrue(report.cancelled)
        self.assertFalse([x for x in self.music.rglob('*') if x.is_file()])
        self.run_sync()
        self.assertTrue(self.target.exists())

    def test_finish_album_and_stop(self):
        self.audio(self.track.with_name('Two.flac'), title='Second', tracknumber=2)
        self.audio(self.library/'Z/Other.flac', album='Last')
        control = Control()
        def update(label, *_):
            if label == 'Copying':
                control.stop(after_album=True)
        self.assertTrue(apply(self.plan(), control=control, progress=update).cancelled)
        self.assertEqual(len(list(self.music.rglob('*.flac'))), 2)

    def test_profile_inheritance(self):
        data = preferences()
        remember(data, 'H2', identify(self.music), Options(artwork='JPEG'))
        data['defaults'] = {'filename': 'artist_title'}
        profile = profile_options(data, 'H2')
        self.assertEqual(profile.artwork, 'JPEG')
        self.assertEqual(profile.filename, 'artist_title')
        self.assertEqual(profile_options(data).artwork, 'Original')

    def test_handoff_stages_only_the_accepted_downloads(self):
        import sort
        self.audio(self.music/'Single.flac', album='Single')
        report = self.run_sync()
        self.audio(self.inbox/'Keep.flac', album='Other')
        staged = sort.stage_sync_batch(report.discovered)
        self.assertEqual(len(staged.live_sources), 1)
        self.assertEqual(set(staged.current_downloads), set(report.discovered))
        self.assertTrue((self.inbox/'Keep.flac').exists())
        copied, = self.inbox.glob('Sync-*/*.flac')
        copied.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            sort.stage_sync_batch(report.discovered)

    def test_sync_keeps_all_pending_approvals_during_checkpoints(self):
        import mixie
        from unittest.mock import patch
        before = [dict(album=n, tracks=[n+'.flac'], import_name='Old', review_status='reviewed')
                  for n in ('Album', 'Single')]
        mixie.save_review_queue(before)
        def checkpoint(*args, **kwargs):
            mixie.save_review_queue([])
            self.assertEqual(mixie.load_review_queue(), before)
        with patch.object(mixie, '_run_main', side_effect=checkpoint):
            mixie.ingest_discoveries({'Sync-1': {}})
        self.assertEqual(mixie.load_review_queue(), before)

    def test_preview_and_execution_use_current_library_settings(self):
        import mixie_config
        plan = self.plan()
        new = self.root/'Alternate'
        new.mkdir()
        mixie_config.save(dict(mixie_config.load(), music_library=str(new)))
        with self.assertRaises(ValueError):
            apply(plan)
        self.assertFalse(self.target.exists())
