"""Upgrade an existing Sync inventory without erasing the player."""
from dataclasses import replace
from unittest.mock import patch
import subprocess

from mutagen import File
from mutagen.flac import Picture

from mixie_runlog import ReviewTranscript, RunRecorder, save_report
from support import WorkspaceCase, make_audio, make_cover
from sync import devices, loudness, music, planner, transfer
from sync.files import checksum
from mixie_library_merge import identical_encoded_audio


class SyncUpgrade(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.player = self.root / 'Player'
        self.player.mkdir()
        self.options = devices.Options(reserve=1, unit='MiB')
        self.path = self.library / 'Original' / 'Track.flac'
        self.path.parent.mkdir(parents=True)

    def sync(self, **change):
        plan = planner.preview(self.player, replace(self.options, **change))
        report = transfer.apply(plan, confirmed=True)
        self.assertEqual(report.errors, [], report.text())
        return report

    def tone(self, path, gain):
        subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i',
                        'sine=duration=2:frequency=480', '-af', f'volume={gain}dB',
                        '-metadata', 'artist=Band', '-metadata', 'album=Record',
                        '-metadata', f'title={path.stem}', '-metadata', 'track=1',
                        '-n', str(path)], check=True, timeout=20)

    def test_album_prefixes_on_existing_card_with_different_folder_case(self):
        import shutil
        folder = self.player / 'Various Artists' / 'Soundtrack'
        folder.mkdir(parents=True)
        for number in range(1, 24):
            title = f'Song {number}'
            source = self.path.with_name(title + '.flac')
            make_audio(source, artist=f'Artist {number}', albumartist='VARIOUS ARTISTS',
                       album='Soundtrack', title=title, tracknumber=str(number))
            shutil.copyfile(source, folder / ('Soundtrack - ' + source.name))
        # These exact copies predate compilation tag normalization. Refresh
        # them once, then changing the layout should still cost zero writes.
        initial = self.sync(filename='album_title')
        self.assertEqual(23, len(initial.done))
        self.assertTrue(all(item.startswith('Update') for item in initial.done))
        self.assertTrue(all(File(f)['albumartist'] == ['Various Artists'] for f in folder.glob('*.flac')))
        self.assertFalse(self.sync(filename='album_title').done)
        # FAT reports the original parent spelling even after a change in capitalization.
        folder.parent.rename(self.player / 'VARIOUS ARTISTS')
        old = self.player / 'VARIOUS ARTISTS/Soundtrack'
        direct = planner.preview(self.player, self.options)
        self.assertEqual(['Move'] * 23, [a.kind for a in direct.actions])
        self.assertFalse(self.sync(mode='Add only').done)
        self.assertEqual(23, len(list(old.glob('*.flac'))))
        plan = planner.preview(self.player, self.options)
        self.assertEqual(['Move'] * 23, [a.kind for a in plan.actions])
        before = {f.name.removeprefix('Soundtrack - '):checksum(f) for f in old.glob('*.flac')}
        result = transfer.apply(plan, confirmed=True)
        self.assertEqual((23, 0, []), (len(result.done), result.written, result.errors))
        reports = (self.script / '.mixie_logs/gui-runs').glob('MIXIE_sync_*.txt')
        self.assertTrue(any('Soundtrack - Song 1.flac → Various Artists/Soundtrack/Song 1.flac'
                            in path.read_text() for path in reports))
        self.assertEqual(before, {f.name:checksum(f) for f in self.player.rglob('*.flac')})
        inventory = devices.inventory(devices.identify(self.player))
        self.assertTrue(all(not r['owned'] for r in inventory['files'].values()))
        self.assertFalse(self.sync().done)

    def test_changed_or_ambiguous_prior_spelling_never_renamed(self):
        import shutil
        make_audio(self.path, artist='Band', album='Record', title='Song', tracknumber='1')
        self.sync(filename='album_title')
        old = self.player / 'BAND/Record/Record - Song.flac'
        (self.player / 'Band').rename(old.parents[1])
        old.write_bytes(old.read_bytes() + b'changed')
        self.assertFalse(planner.preview(self.player, self.options).selection())
        shutil.copyfile(old, old.with_name('record - song.flac'))
        report = self.sync()
        self.assertEqual((1, []), (report.conflicts, report.done))
        self.assertEqual(2, len(list(self.player.rglob('*.flac'))))

    def test_reports_keep_selected_and_skipped_actions_separate(self):
        make_audio(self.path, artist='Band', album='Record', title='Song', tracknumber='1')
        transfer.apply(planner.preview(self.player, self.options), selection=[])
        report, = (self.script / '.mixie_logs/gui-runs').glob('MIXIE_sync_*.txt')
        self.assertIn('Skipped · Copy · Band/Record/Song.flac', report.read_text())
        self.assertFalse(list(self.player.rglob('*.flac')))

    def test_stale_plan_reports_the_failure_and_does_not_retry(self):
        make_audio(self.path, artist='Band', album='Record', title='Song', tracknumber='1')
        plan = planner.preview(self.player, self.options)
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, 'changed since preview'):
            transfer.apply(plan)
        report, = (self.script / '.mixie_logs/gui-runs').glob('MIXIE_sync_*.txt')
        self.assertIn('Sync stopped · ValueError', report.read_text())
        self.assertIn('0 operations completed, 1 failed', report.read_text())
        self.assertFalse(list(self.player.rglob('*.flac')))

    def test_two_private_reports_per_operation_preserve_ingest_history(self):
        scan = RunRecorder(self.script, 'ingest')
        scan.close()
        for number in range(3):
            for operation in ('sync', 'migration'):
                path = save_report(self.script, operation, [f'Run {number}'])
                self.assertEqual(0o600, path.stat().st_mode & 0o777)
        for operation in ('sync', 'migration'):
            self.assertEqual(2, len(list(path.parent.glob(f'MIXIE_{operation}_*.txt'))))
        self.assertEqual(scan.text_path, ReviewTranscript.for_review(self.script).text_path)
        self.assertTrue(scan.text_path.with_suffix('.events.jsonl').is_file())

    def test_measure_existing_library_then_reuse_across_layouts_and_cards(self):
        second = self.path.with_name('Loud.mp3')
        self.tone(self.path, -10)
        self.tone(second, 12)
        sources = {p: checksum(p) for p in (self.path, second)}
        self.sync()
        with patch.object(loudness, 'measure', wraps=loudness.measure) as measure:
            report = self.sync(replaygain=True)
            self.assertEqual(len(report.done), 2)
            self.assertTrue(all(item.startswith('Update') for item in report.done))
            for p in sources:
                target = self.player / 'Band' / 'Record' / p.name
                self.assertEqual(checksum(p), sources[p])
                self.assertTrue(identical_encoded_audio(p, target))
                audio = File(target)
                prefix = 'TXXX:' if p == second else ''
                gain = float(str(audio[prefix+'REPLAYGAIN_TRACK_GAIN'][0]).split()[0])
                self.assertTrue(gain < 0 if p == second else gain > 0)
                self.assertGreater(float(str(audio[prefix+'REPLAYGAIN_TRACK_PEAK'][0])), 0)
            self.assertEqual(self.sync(replaygain=True, verification='Deep').written, 0)
            self.assertEqual(len(self.sync(replaygain=True, folders=('Album',)).done), 2)
            self.player = self.root / 'Second'
            self.player.mkdir()
            self.sync(replaygain=True)
            self.assertEqual(measure.call_count, 2)
        self.sync()
        self.assertEqual(checksum(self.player / 'Band/Record/Track.flac'), sources[self.path])

    def test_alias_uses_both_hashes_and_only_prunes_created_folders(self):
        make_audio(self.path, artist='Motley Crue', album='Live', title='Song', tracknumber='1')
        with patch.object(music, 'preferred_credit', side_effect=lambda v:v):
            self.sync()
        former = self.player / 'Motley Crue'
        old = former / 'Live/Song.flac'
        self.assertTrue(old.exists())
        before = old.read_bytes()
        old.write_bytes(before+b'changed')
        report = self.sync()
        self.assertEqual(report.conflicts, 1)
        self.assertIn('Completed with warnings', report.text())
        self.assertFalse(report.done)
        old.write_bytes(before)
        self.assertEqual(self.sync().done, ['Move   Mötley Crüe/Live/Song.flac'])
        self.assertFalse(former.exists())
        self.assertEqual((self.player/'Mötley Crüe/Live/Song.flac').read_bytes(), before)
        self.assertFalse(self.sync().done)

    def test_cover_comparison_uses_exported_jpeg_and_preserves_user_changes(self):
        make_audio(self.path, artist='Band', album='Live', title='Song', tracknumber='1')
        png = make_cover()['data']
        (self.path.parent/'cover.png').write_bytes(png)
        target = self.player/'Band/Live/cover.jpg'
        target.parent.mkdir(parents=True)
        target.write_bytes(music.convert_image(png,'JPEG',0)[0])
        self.assertEqual(self.sync(external_cover=True).conflicts, 0)
        self.assertEqual(self.sync(external_cover=True).written, 0)
        target.write_bytes(b'personal image')
        self.assertEqual(self.sync(external_cover=True).conflicts, 1)
        self.assertEqual(target.read_bytes(), b'personal image')
        self.sync(folders=('Album',))
        self.assertTrue(target.parent.is_dir())

    def test_album_art_and_gain_together_silence_has_no_boost(self):
        make_audio(self.path, artist='Band', album='Live', title='Song', tracknumber='1')
        audio = File(self.path)
        pic = Picture()
        pic.data, pic.mime, pic.type = make_cover()['data'], 'image/png', 3
        audio.add_picture(pic)
        audio.save()
        self.sync(replaygain=True, artwork='JPEG')
        result = File(self.player/'Band/Live/Song.flac')
        self.assertEqual(result['replaygain_track_gain'], ['+0.00 dB'])
        self.assertEqual(result.pictures[0].mime, 'image/jpeg')
        self.assertEqual(File(self.path).pictures[0].mime, 'image/png')
