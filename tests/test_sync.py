"""Disconnected, disposable sync runs. All music is generated locally."""
from dataclasses import replace
from unittest.mock import patch
import shutil

from mutagen import File
from mutagen.flac import Picture

import mixie_sync as sync
import test_staged_completion as completion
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

    def test_scan_levels_are_saved_and_refresh_only_the_required_tags(self):
        self.run_sync()
        for mode, reads in (('Quick', 0), ('Standard', 1), ('Deep', 2)):
            with patch.object(sync, 'read', wraps=sync.read) as read:
                plan = self.plan(verification=mode)
                self.assertFalse(plan.selection(), mode)
                self.assertEqual(read.call_count, reads, mode)
        data = preferences()
        remember(data, 'H2', identify(self.music), replace(self.opts, verification='Quick'))
        self.assertEqual(profile_options(data, 'H2').verification, 'Quick')
        data['defaults'] = {'full': True}
        self.assertEqual(profile_options(data).verification, 'Deep')
        self.assertEqual(profile_options(data, 'H2').verification, 'Quick')
        with self.assertRaises(ValueError):
            self.plan(verification='Never')

    def test_quick_refreshes_changed_device_even_with_restored_mtime(self):
        import os
        self.run_sync()
        saved = self.target.stat()
        changed = bytearray(self.target.read_bytes())
        changed[-8] ^= 1
        self.target.write_bytes(changed)
        os.utime(self.target, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        with patch.object(sync, 'read', wraps=sync.read) as read:
            plan = self.plan(verification='Quick')
            self.assertEqual(read.call_count, 1)
            self.assertEqual([a.kind for a in plan.actions], ['Replace'])
            self.assertFalse(plan.selection())

    def test_missing_cache_falls_back_to_live_tags(self):
        self.run_sync()
        data = sync.inventory(identify(self.music))
        for row in data['files'].values():
            row.pop('device_info')
            row['source_info']['tags']['title'] = 'Wrong'
        with patch.object(sync, 'inventory', return_value=data), patch.object(sync, 'read', wraps=sync.read) as read:
            self.assertFalse(self.plan(verification='Quick').selection())
            self.assertEqual(read.call_count, 2)

    def test_convert_one_shared_cover_once_per_album(self):
        import mixie_sync_music as music
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGB', (128, 128), 'black').save(buf, format='PNG')
        for path in (self.track, self.audio(self.track.with_name('next.flac'), title='Another', tracknumber='2')):
            f = File(path)
            pic = Picture()
            pic.mime, pic.data, pic.type = 'image/png', buf.getvalue(), 3
            f.add_picture(pic)
            f.save()
        plan = self.plan(artwork='JPEG', external_cover=True)  # preview sizes the sidecar
        with patch.object(music, '_convert_image', wraps=music._convert_image) as convert:
            self.assertFalse(apply(plan).errors)
            self.assertEqual(convert.call_count, 1)
        self.assertEqual(File(self.target).pictures[0].mime, 'image/jpeg')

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

    def test_oversize_jpeg_preview_scales_before_loading_and_preserves_original(self):
        from io import BytesIO
        from unittest.mock import patch
        from PIL import Image
        import mixie_artwork as art
        from mixie_sync_music import convert_image
        out = BytesIO()
        Image.new('RGB', (4100, 4010), 'purple').save(out, 'JPEG')
        data = out.getvalue()
        with patch.object(art, 'MAX_PIXELS', 6_000_000):
            self.assertEqual(art.normalized_image(data), (data, 'image/jpeg'))
            small, mime, width, height = convert_image(data, 'JPEG', 600)
            self.assertEqual(width, 600)
            self.assertLess(height, 600)
            self.assertEqual(mime, 'image/jpeg')
            self.assertNotEqual(small, data)

    def test_artwork_failure_only_defers_affected_album(self):
        f = File(self.track)
        cover = Picture()
        cover.mime, cover.type, cover.data = 'image/png', 3, b'invalid image'
        f.add_picture(cover)
        f.save()
        self.audio(self.library / 'Next' / 'Track.flac', album='Zulu', title='Other')
        result = apply(self.plan(artwork='JPEG'), confirmed=True)
        self.assertEqual(len(result.errors), 1)
        self.assertIn('Artwork', result.errors[0])
        self.assertTrue((self.music/'Group/Zulu/Other.flac').is_file(), result.text())
        self.assertFalse(self.target.exists())

    def test_known_credits_share_a_device_folder_without_rewriting_tags(self):
        track = File(self.track)
        track['albumartist'] = 'VARIOUS ARTISTS'
        track.save()
        self.audio(self.library/'Next/Track.flac', albumartist='Various Artists', album='Second')
        self.audio(self.library/'Live/Track.flac', albumartist='Motley Crue', album='Live')
        before = checksum(self.track)
        self.run_sync()
        self.assertEqual({'Various Artists', 'Mötley Crüe'}, {p.name for p in self.music.iterdir() if p.is_dir()})
        self.assertEqual(len(list((self.music / 'Various Artists').rglob('*.flac'))), 2)
        self.assertEqual(before, checksum(self.track))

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

    def test_empty_library_can_receive_music_without_authorizing_removals(self):
        self.track.unlink()
        single = self.audio(self.music/'Single.flac', album='Single')
        self.assertEqual(len(self.run_sync().discovered), 1)
        self.assertTrue(single.exists())
        with self.assertRaises(ValueError):
            self.plan(empty_trash=True)

    def test_better_encode_is_submitted_for_evaluation(self):
        self.track.unlink()
        self.audio(self.track.with_suffix('.mp3'))
        self.audio(self.music/'Better.flac')
        plan = self.plan()
        self.assertIn('Upgrade', [x.kind for x in plan.actions])
        self.assertNotIn('Copy', [x.kind for x in plan.actions])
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

    def test_new_library_never_inherits_delete_authority(self):
        import mixie_config
        self.run_sync()
        different = self.root/'Alternate'
        self.audio(different/'Z.flac', album='Elsewhere')
        mixie_config.save(dict(mixie_config.load(), music_library=str(different)))
        for _ in range(2):
            plan = self.plan(mode='Mirror')
            self.assertNotIn('Mirror', [a.kind for a in plan.actions])
            self.assertFalse(apply(plan, confirmed=True).errors)
        self.assertEqual(checksum(self.target), checksum(self.track))

    def test_library_reused_path_for_different_album(self):
        self.run_sync()
        song = File(self.track)
        song['album'] = 'Album (Deluxe)'
        song.save()
        self.assertEqual(self.plan().actions[0].kind, 'Conflict')
        self.assertFalse(self.run_sync().written)
        self.assertEqual(File(self.target)['album'], ['Album'])

    def test_one_time_selection_keeps_exclusion(self):
        self.run_sync()
        self.target.unlink()
        p = self.plan()
        self.assertTrue(p.missing)
        apply(p, {0})
        self.assertEqual(self.plan().excluded, p.missing)
        self.audio(self.track.with_name('New.flac'), title='Second', tracknumber='2')
        self.assertFalse(self.plan().selection())
        apply(self.plan(), exclusions=set())
        self.assertEqual(len(self.plan().selection()), 1)

    def test_artwork_and_layout_can_change_together(self):
        src = File(self.track)
        picture = Picture()
        picture.mime, picture.data, picture.type = 'image/png', make_cover()['data'], 3
        src.add_picture(picture)
        src.save()
        self.run_sync()
        change = dict(artwork='JPEG', folders=('Track artist', 'Album'), external_cover=True)
        plan = self.plan(**change)
        self.assertEqual([a.kind for a in plan.actions], ['Update', 'Copy'])
        self.assertLess(plan.actions[1].amount, self.track.stat().st_size)
        with self.assertRaises(ValueError):
            apply(plan)
        self.run_sync(**change)
        self.assertFalse(self.target.exists())
        self.assertEqual(File(self.music/'Guest/Album/Song.flac').pictures[0].mime, 'image/jpeg')
        self.assertFalse(self.plan(**change).selection())

    def test_unmanaged_matching_audio_needs_opt_in_for_tag_refresh(self):
        local = self.music/'Old name.flac'
        shutil.copyfile(self.track, local)
        changed = File(local)
        changed['genre'] = 'Other'
        changed.save()
        p = self.plan()
        self.assertEqual([a.kind for a in p.actions], ['Replace'])
        self.assertFalse(p.selection())
        self.assertTrue(local.exists())
        self.assertFalse(apply(p, {0}, confirmed=True).errors)
        self.assertEqual(checksum(self.track), checksum(self.target))
        self.assertFalse(local.exists())

    def test_add_only_leaves_existing_layout_and_tags(self):
        self.run_sync()
        self.run_sync(mode='Add only', folders=('Genre',))
        self.assertTrue(self.target.exists())
        self.assertFalse((self.music/'Soul').exists())

    def test_full_check_catches_changed_audio_with_same_mtime_and_size(self):
        import os
        self.run_sync()
        stamp = self.target.stat().st_mtime_ns
        data = bytearray(self.target.read_bytes())
        data[-8] ^= 1
        self.target.write_bytes(data)
        os.utime(self.target, ns=(stamp, stamp))
        plan = self.plan(full=True)
        self.assertFalse(plan.selection())
        self.assertEqual([a.kind for a in plan.actions], ['Replace'])

    def test_stale_device_bytes_cannot_be_overwritten_when_layout_changes(self):
        import os
        self.run_sync()
        stamp = self.target.stat().st_mtime_ns
        data = bytearray(self.target.read_bytes())
        data[-5] ^= 1
        self.target.write_bytes(data)
        os.utime(self.target, ns=(stamp, stamp))
        plan = self.plan(folders=('Genre',))
        self.assertFalse(plan.selection())
        self.assertEqual([a.kind for a in plan.actions], ['Conflict'])

    def test_device_replaced_after_preview(self):
        p = self.plan()
        self.music.rename(self.card/'Unplugged')
        self.music.mkdir()
        with self.assertRaises(ValueError):
            apply(p)
        self.assertFalse(list(self.music.iterdir()))

    def test_broken_readback_never_replaces_working_copy(self):
        from unittest.mock import patch
        self.run_sync()
        start = checksum(self.target)
        changed = File(self.track)
        changed['genre'] = 'New genre'
        changed.save()
        def corrupt(phase, *args):
            if phase == 'Copying':
                self.corrupt = next(self.music.rglob('.mixie-copy-*.tmp'))
        import os
        fsync = os.fsync
        def flush(fd):
            fsync(fd)
            if getattr(self, 'corrupt', None) and self.corrupt.exists():
                self.corrupt.write_bytes(b'failed')
        with patch('mixie_sync_transfer.os.fsync', side_effect=flush):
            report = apply(self.plan(), confirmed=True, progress=corrupt)
        self.assertIn('checksum failed', report.errors[0])
        self.assertEqual(checksum(self.target), start)
        self.assertFalse(self.corrupt.exists())

    def test_second_file_interrupted_is_offered_next_time(self):
        self.audio(self.track.with_name('Two.flac'), title='Second', tracknumber='2')
        control = Control()
        def progress(phase, index, total, filename):
            if phase == 'Copying' and filename.endswith('Second.flac'):
                control.stop()
        report = apply(self.plan(), control=control, progress=progress)
        self.assertTrue(report.cancelled)
        self.assertTrue(self.target.exists())
        next_plan = self.plan()
        self.assertEqual(len(next_plan.selection()), 1)
        self.assertFalse(next_plan.missing)
        self.assertFalse(apply(next_plan).errors)
        self.assertFalse(self.plan().selection())


class InboxHandoff(completion.StagedFixture):
    def test_device_delivery_verified_with_other_work_pending(self):
        import mixie
        from unittest.mock import patch
        self.stage_inputs('Earlier')
        staged = {x: checksum(x) for x in self.stage.rglob('*.flac')}
        keep = self.song('Keep', 'keep.flac', 'Other', 'Someone', 'Waiting', 'waiting')
        before = [dict(album='Earlier', tracks=[str(x) for x in staged],
                       import_name='Band - Earlier', review_status='reviewed')]
        mixie.save_review_queue(before)
        delivery = 'Sync-' + '2'*32
        self.release('new', 'Discovered', 'Artist', ['A', 'B'])
        files = {}
        for i, name in enumerate(('A', 'B'), 1):
            p = self.song(delivery, name+'.flac', 'Discovered', 'Artist', name,
                          'new-'+str(i), str(i)+'/2', cover=False)
            song = File(p)
            image = Picture()
            image.type, image.mime, image.data = 3, 'image/png', self.cover['data']
            song.add_picture(image)
            song.save()
            files[p.name] = checksum(p)
        with patch.object(mixie, 'preview_album', wraps=mixie.preview_album) as previews, \
                patch.object(mixie, 'finish_prior_cleanup_before_ingest',
                             wraps=mixie.finish_prior_cleanup_before_ingest) as cleanup:
            mixie.ingest_discoveries({delivery: files})
            # The commit preflight still checks for pending recovery with cleanup disabled.
            self.assertFalse(any(call.kwargs.get('allow_source_cleanup') for call in cleanup.call_args_list))
        self.assertEqual(previews.call_count, 1, self.log.getvalue())
        self.assertEqual(len(list(self.library.rglob('*.flac'))), 2, self.log.getvalue())
        self.assertTrue(keep.exists())
        self.assertFalse((self.inbox/delivery).exists(), self.log.getvalue())
        self.assertEqual({x: checksum(x) for x in self.stage.rglob('*.flac')}, staged)
        self.assertEqual(mixie.load_review_queue(), before)
