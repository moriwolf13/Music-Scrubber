"""Audio comparisons are limited to plausible copies during Auto-Ingest."""
from array import array
from copy import deepcopy
import hashlib
from io import BytesIO
from pathlib import Path
from random import Random
import subprocess
from threading import Event
from unittest.mock import patch
import zipfile

from mutagen.flac import FLAC

import audio
from backups import library as backup, singles
import mixie
import mixie_finalizer as final
import mixie_retest as rt
import mixie_retest_report as report
import mixie_staging as stage
import sort
import tag
from ingest import fingerprints, library_copies, ownership
from media import copies
from test_staged_completion import StagedFixture


class AudioCopies(StagedFixture):
    def test_local_inspections_overlap_but_keep_input_order_and_per_track_errors(self):
        paths = [self.track_path('Check/' + name) for name in ('A.flac','B.flac','C.flac')]
        album = {'album':'Check', 'tracks':[{'path':p} for p in paths]}
        other = Event()
        def inspect(path):
            if path == paths[0]:
                self.assertTrue(other.wait(5), 'The next local inspection never started')
            if path == paths[1]:
                other.set()
                raise OSError('bad audio')
            return {'duration':2, 'fingerprint':path.stem}, None
        with patch.object(audio, 'inspect_audio', side_effect=inspect), patch.object(fingerprints, 'File', return_value=None):
            _, found = fingerprints._local_fingerprints(album, paths[0].parent)
        self.assertEqual(list(found), paths)
        self.assertEqual(found[paths[1]]['inspection_error'], 'bad audio')
        self.assertEqual(found[paths[2]]['fingerprint']['fingerprint'], 'C')

    def test_local_result_is_rechecked_after_waiting_for_an_earlier_track(self):
        paths = [self.track_path('Check/' + name) for name in ('A.flac','B.flac')]
        album = {'album':'Check', 'tracks':[{'path':p} for p in paths]}
        other = Event()
        def inspect(path):
            if path == paths[0]:
                self.assertTrue(other.wait(5))
                paths[1].write_bytes(b'replacement audio')
            else:
                other.set()
            return {'duration':2, 'fingerprint':path.stem}, None
        with patch.object(audio, 'inspect_audio', side_effect=inspect), patch.object(fingerprints, 'File', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'changed during fingerprinting'):
                fingerprints._local_fingerprints(album, paths[0].parent)

    def tone(self, name, title, *, disc=None, effect='anull', artist='Band'):
        path = self.inbox/'Purchase'/name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi',
                        '-i', 'sine=frequency=735:duration=2', '-af', effect,
                        '-sample_fmt', 's16', str(path)], check=True)
        track = FLAC(path)
        track.update(title=title, album='Sky', artist=artist, albumartist='Band', tracknumber='1/2')
        if disc:
            track.update(discnumber=str(disc), disctotal='2')
        track.save()
        return path

    def prepare(self, *, same_fingerprint=False):
        before = sort.file_manifest(self.inbox)
        with patch.object(copies, 'same_waveform', side_effect=AssertionError('staging is tags only')):
            sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()

        def inspect(path):
            return {'duration': 2, 'fingerprint': 'same' if same_fingerprint else Path(path).name}, None

        with patch.object(audio, 'inspect_audio', side_effect=inspect):
            inspected = fingerprints.prepare(album, set(), [])
        self.assertEqual(before, sort.file_manifest(self.inbox))
        self.assertEqual(len(inspected), len(album['tracks']))
        return album['tracks']

    def test_curly_apostrophe_and_fixed_gain_keep_disc_copy_and_both_source_claims(self):
        self.tone('Loose.flac', 'Don’t Go', effect='volume=0.6')
        self.tone('Disc 1/Disc.flac', "Don't Go", disc=1)
        tracks = self.prepare()
        self.assertEqual([row['disc_number'] for row in tracks], [('1',)])
        plan, = stage.records().values()
        leaf, = plan['tracks']
        self.assertEqual(len(plan['tracks'][leaf]), 2)
        proof = plan['fingerprint_copies'][leaf]
        self.assertEqual(set(proof['sources']), set(plan['tracks'][leaf]))
        self.assertEqual(proof['fingerprint_sha256'], hashlib.sha256(b'Disc.flac').hexdigest())

    def test_same_intro_and_total_duration_cannot_hide_a_different_ending(self):
        self.tone('First.flac', 'Signal')
        self.tone('Second.flac', 'Signal', effect=r'volume=0:enable=gte(t\,1.5)')
        self.tone('Third.flac', 'Signal', effect=r'volume=0:enable=gte(t\,1.5)')
        self.assertEqual(len(self.prepare(same_fingerprint=True)), 2)
        plan, = stage.records().values()
        self.assertEqual(sorted(map(len, plan['tracks'].values())), [1, 2])

    def test_failed_comparison_retains_both_files(self):
        self.tone('One.flac', 'Signal')
        self.tone('Two.flac', 'Signal', effect='volume=0.75')
        with patch.object(copies, 'same_waveform', return_value=False):
            self.assertEqual(len(self.prepare()), 2)

    def test_shared_fingerprint_does_not_allow_approximate_matching_across_credits(self):
        self.tone('Artist.flac', 'Signal')
        self.tone('Tribute.flac', 'Signal', artist='Other', effect='volume=0.9')
        with patch.object(copies, 'same_waveform', side_effect=AssertionError('different credits')):
            self.assertEqual(len(self.prepare(same_fingerprint=True)), 2)

    def test_distinct_disc_version_and_artist_do_not_trigger_a_cross_fingerprint_comparison(self):
        self.tone('First.flac', 'Signal', disc=1)
        self.tone('Second.flac', 'Signal', disc=2)
        self.tone('Guest.flac', 'Signal', artist='Guest')
        self.tone('Concert.flac', 'Signal (Live)')
        self.tone('Signal [2011 Remaster].flac', 'Signal')
        with patch.object(fingerprints, '_full_copy', side_effect=AssertionError('different appearances')):
            self.assertEqual(len(self.prepare()), 5)

    def test_no_confirmation_for_silence_nonfinite_samples_different_lengths_or_shifted_audio(self):
        def stream(samples):
            return BytesIO(array('f', samples).tobytes())
        for a, b in [([0], [0]), ([1], [float('nan')]), ([1], [1, 1]),
                     ([1, 0], [0, 1]), ([1, 1], [1, .5])]:
            self.assertFalse(copies._same_signal(stream(a), stream(b), 4, 1))

    def test_stream_alignment_with_gain_stereo_noise_and_silent_boundaries(self):
        rng = Random(6)
        def stream(values):
            return BytesIO(array('f', values).tobytes())
        samples = [0.] * 24000 + [rng.uniform(-.65, .65) for _ in range(140000)] + [0.] * 18000
        shifted = [0.] * 24 + samples[:-24]  # 12 whole stereo frames
        shifted = [v * .75 + rng.uniform(-.00045, .00045) for v in shifted]
        for first, second in ((samples, shifted), (shifted, samples)):
            self.assertTrue(copies._same_signal(stream(first), stream(second), 44100, 2))
        for index in (0, -1):
            with self.subTest(index=index):
                changed = shifted.copy()
                changed[index] = .3
                self.assertFalse(copies._same_signal(stream(samples), stream(changed), 44100, 2))

    def test_high_global_correlation_cannot_hide_a_short_edit_or_a_changed_delay(self):
        rng = Random(51)
        signal = [rng.uniform(-.6, .6) for _ in range(80000)]
        def compare(other):
            return copies._same_signal(BytesIO(array('f', signal)), BytesIO(array('f', other)), 8000, 1)
        changed = signal.copy()
        changed[1000] += .13  # global correlation > .99999, but the local error is too large
        self.assertFalse(compare(changed))
        self.assertFalse(compare(signal[:40000] + [0.] + signal[40000:-1]))
        self.assertFalse(compare([0.] * 41 + signal))
        self.assertFalse(compare(signal + [.1]))
        self.assertTrue(compare(signal + [0.] * 10))
        self.assertFalse(compare([v + rng.uniform(-.004, .004) for v in signal]))

    def existing_copy(self, *, automatic=False, second=False):
        for key, path in {'ROOT':self.script, 'BACKUP':self.backup, 'MARKER':self.script/'marker'}.items():
            self.stack.enter_context(patch.object(rt, key, path))
        self.release('r', 'Sky', 'Band', ['Signal', 'Finale'])
        self.tone('Disc 1/Main.flac', 'Signal', disc=1)
        loose = self.tone('Extra.flac', 'Signal', effect='adelay=12S')
        self.song('Purchase', 'Finale.flac', 'Sky', 'Band', 'Finale', 'r-2', '2/2')
        self.tokens.update({'Main.flac': 'r-1', 'Extra.flac': 'unused'})
        self.album = self.library/'Band/Sky'
        self.album.mkdir(parents=True)
        self.extra = self.album/loose.name
        self.extra.write_bytes(loose.read_bytes())
        if second:
            another = self.tone('Other.flac', 'Signal', effect='adelay=18S')
            self.tokens[another.name] = 'unused-2'
            (self.album/another.name).write_bytes(another.read_bytes())
        self.digest = sort.file_checksum(self.extra).hex()
        self.current = self.backup/'Library/Band/Sky.zip'
        if automatic:
            self.ingest()
        else:
            # Reproduce a finalized import created before library copy cleanup.
            with patch.object(ownership, 'consolidate_library', return_value=[]):
                self.ingest()
            self.assertEqual(3 + int(second), len(list(self.album.rglob('*.flac'))), self.log.getvalue())
            self.assertEqual(backup.inspect_zip(self.current)[0][self.extra.name], self.digest)

    def check_repaired(self):
        live = sort.file_manifest(self.album)
        self.assertEqual(2, len(list(self.album.rglob('*.flac'))), self.log.getvalue())
        self.assertFalse(self.extra.exists())
        saved, _, _ = backup.inspect_zip(self.current)
        self.assertEqual({k:v for k,v in saved.items() if k != backup.MANIFEST}, live)
        previous, = (self.backup/backup.RETAINED).rglob('*.zip')
        self.assertEqual(backup.inspect_zip(previous, retained=True)[0][self.extra.name], self.digest)
        self.assertEqual(singles.verified_members(self.album), {self.extra.name:self.digest})
        state = final._state()
        row, = state['finalized'].values()
        self.assertEqual(row['library_hashes'], {**live, self.extra.name:self.digest})
        self.assertEqual(report.quick_check()['unchanged'], 1)
        final._validate_archives(row)
        issue = dict(import_name=row['import_name'], tracks=row['tracks'])
        self.assertTrue(final.is_album_finalized(mixie, issue, expected_fingerprint=row['fingerprint']))
        for transaction in state['completed'].values():
            final._validate_archives(transaction)
        self.assertEqual(library_copies.reconcile({self.album}, apply=True), 0)

    def test_ingest_removes_only_the_confirmed_copy_from_an_existing_album_and_zip(self):
        self.existing_copy(automatic=True)
        self.check_repaired()
        before = sort.file_manifest(self.library)
        self.ingest()
        self.assertEqual(before, sort.file_manifest(self.library))

    def test_offline_album_command_previews_then_repairs_without_another_ingest(self):
        self.existing_copy()
        state = final._state()
        self.assertEqual(report.quick_check()['albums'][0]['extra'], ['Extra.flac'])
        before, zips = sort.file_manifest(self.library), sort.file_manifest(self.backup)
        args = ['--library-copies', 'Band/Sky']
        with patch.object(audio, 'identify_audio', side_effect=AssertionError('online lookup')):
            self.assertEqual(rt.cli(args), 0)
            self.assertIn('Would consolidate Extra.flac', self.log.getvalue())
            self.assertEqual(before, sort.file_manifest(self.library))
            self.assertEqual(zips, sort.file_manifest(self.backup))
            self.assertEqual(rt.cli(args + ['--apply']), 0)
            self.assertEqual(rt.cli(args + ['--apply']), 0)
        self.assertEqual(state, final._state())
        self.check_repaired()

    def test_repaired_artist_spelling_keeps_the_existing_copy_proof(self):
        import mixie_versions
        self.existing_copy()
        target = self.library/'Bänd'/'Sky'
        target.parent.mkdir()
        with patch.dict(mixie_versions._PREFERRED, {'band':'Bänd'}):
            rt.cli(['--artist-folders', '--apply'])
            self.assertEqual(report.quick_check()['albums'][0]['extra'], ['Extra.flac'])
            self.assertEqual(library_copies.reconcile({target}, apply=True), 1)
            self.assertEqual(2, len(list(target.rglob('*.flac'))))
            self.assertEqual(singles.verified_members(target), {'Extra.flac':self.digest})
            self.assertEqual(1, report.quick_check()['unchanged'])
            row, = final._state()['finalized'].values()
            final._validate_archives(row)
            self.assertEqual(0, library_copies.reconcile({target}, apply=True))

    def test_copy_cleanup_cannot_remove_music_when_zip_publication_fails(self):
        self.existing_copy()
        before, zips = sort.file_manifest(self.library), sort.file_manifest(self.backup)
        with patch.object(backup, 'publish', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                library_copies.reconcile({self.album}, apply=True)
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertEqual(zips, sort.file_manifest(self.backup))
        self.assertEqual(library_copies.reconcile({self.album}, apply=True), 1)
        self.check_repaired()

    def test_reused_delivery_name_does_not_hide_the_matching_source_occurrence(self):
        self.existing_copy()
        state = final._state()
        row, = state['finalized'].values()
        stale = deepcopy(row)
        stale['sources'][0]['provenance']['transaction_id'] = '0' * 32
        with patch.object(final, '_state', return_value={**state, 'finalized':{'old':stale, 'current':row}}):
            self.assertEqual(library_copies.reconcile({self.album}, apply=True), 1)
        self.check_repaired()
        old = deepcopy(row)
        old['library_hashes'].pop(self.extra.name)
        old['library']['file_sha256'] = '0' * 64
        self.assertEqual(report._check_album(self.album, sort.file_manifest(self.album),
                                             [old, row], self.current), ('Unchanged', []))

    def test_no_audio_is_removed_without_a_grouped_source_checksum(self):
        self.existing_copy()
        row, = final._state()['finalized'].values()
        self.assertEqual(set(library_copies._candidates(row, self.album)), {self.extra.name})
        row['library_hashes'][self.extra.name] = '0' * 64
        self.assertFalse(library_copies._candidates(row, self.album))
        row['library_hashes'][self.extra.name] = self.digest
        row['import_receipt']['evidence']['partial'] = True
        self.assertFalse(library_copies._candidates(row, self.album))

    def test_corrupt_live_zip_blocks_cleanup_of_existing_copy(self):
        self.existing_copy()
        self.current.write_bytes(b'unrecognized')
        before = sort.file_manifest(self.library)
        with self.assertRaises((RuntimeError, ValueError, zipfile.BadZipFile)):
            library_copies.reconcile({self.album}, apply=True)
        self.assertEqual(before, sort.file_manifest(self.library))
        self.assertEqual(self.current.read_bytes(), b'unrecognized')

    def test_interrupted_copy_cleanup_rechecks_both_zips_before_resuming(self):
        self.existing_copy()
        unlink = Path.unlink
        def stop(path, *args, **kwargs):
            if path == self.extra:
                raise OSError('interrupted')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', stop):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                library_copies.reconcile({self.album}, apply=True)
        self.assertTrue(self.extra.exists())
        previous, = (self.backup/backup.RETAINED).rglob('*.zip')
        data = previous.read_bytes()
        previous.write_bytes(b'broken')
        with self.assertRaises(zipfile.BadZipFile):
            library_copies.reconcile({self.album}, apply=True)
        self.assertTrue(self.extra.exists())
        previous.write_bytes(data)
        self.assertEqual(library_copies.reconcile({self.album}, apply=True), 1)
        self.check_repaired()

    def test_receipt_is_durable_before_last_copy_removal(self):
        self.existing_copy()
        sync = sort._sync_directory
        def stop(folder):
            if folder == self.album and not self.extra.exists():
                raise OSError('interrupted')
            return sync(folder)
        with patch.object(sort, '_sync_directory', side_effect=stop):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                library_copies.reconcile({self.album}, apply=True)
        self.assertFalse(self.extra.exists())
        self.check_repaired()

    def test_interruption_between_two_copies_resumes_only_the_remaining_file(self):
        self.existing_copy(second=True)
        unlink = Path.unlink
        removed = []
        def stop(path, *args, **kwargs):
            if path.parent == self.album:
                if removed:
                    raise OSError('interrupted')
                removed.append(path)
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', stop):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                library_copies.reconcile({self.album}, apply=True)
        self.assertFalse(removed[0].exists())
        self.assertEqual(library_copies.reconcile({self.album}, apply=True), 1)
        self.assertEqual(2, len(list(self.album.rglob('*.flac'))))
        with patch.object(backup, 'inspect_zip', wraps=backup.inspect_zip) as inspect:
            self.assertEqual(set(singles.verified_members(self.album)), {'Extra.flac', 'Other.flac'})
            self.assertEqual(2, inspect.call_count)
        self.assertEqual(report.quick_check()['unchanged'], 1)
        final._validate_archives(next(iter(final._state()['finalized'].values())))

    def test_ingest_reports_deferred_library_cleanup_when_audio_cannot_be_confirmed(self):
        with patch.object(library_copies, '_same_slot', return_value=False):
            self.existing_copy(automatic=True)
        self.assertTrue(self.extra.exists())
        self.assertIn('Library copy cleanup deferred', self.log.getvalue())
        self.assertIn('Awaiting safe cleanup: 1', self.log.getvalue())
        self.assertEqual(report.quick_check()['albums'][0]['extra'], ['Extra.flac'])

    def test_copies_from_different_discs_or_editions_are_protected(self):
        primary = self.tone('Disc 1/Main.flac', 'Signal', disc=1)
        extra = self.tone('Disc 2/Extra.flac', 'Signal', disc=1)
        folder = primary.parent.parent
        self.assertFalse(library_copies._same_slot(folder, 'Disc 1/Main.flac', 'Disc 2/Extra.flac'))
        extra = extra.rename(folder/extra.name)
        track = FLAC(extra)
        for changes in (dict(discnumber='2'), dict(discnumber='1', title='Signal (Live)'),
                        dict(title='Signal', albumartist='Another Band')):
            track.update(changes)
            track.save()
            self.assertFalse(library_copies._same_slot(folder, 'Disc 1/Main.flac', 'Extra.flac'))

    def test_repair_refuses_changes_to_the_album_or_a_conflicting_position(self):
        self.existing_copy()
        before = sort.file_manifest(self.backup)
        extra = FLAC(self.extra)
        extra.update(tracknumber='2/2')
        extra.save()
        keeper = next(p for p in self.album.rglob('*.flac') if p != self.extra and FLAC(p)['title'] == ['Signal'])
        self.assertFalse(library_copies._same_slot(self.album, keeper.name, self.extra.name))
        with self.assertRaisesRegex(ValueError, 'inventory changed'):
            library_copies.reconcile({self.album}, apply=True)
        self.assertTrue(self.extra.exists())
        self.assertEqual(before, sort.file_manifest(self.backup))

    def test_failed_archive_preserves_both_copies_until_retry_and_repeat_is_idle(self):
        self.release('r', 'Sky', 'Band', ['Signal', 'Finale'])
        self.tone('Disc 1/Main.flac', 'Signal', disc=1)
        self.tone('Extra.flac', 'Signal', effect='adelay=12S')
        self.song('Purchase', 'Finale.flac', 'Sky', 'Band', 'Finale', 'r-2', '2/2')
        self.tokens.update({'Main.flac': 'r-1', 'Extra.flac': 'unused'})
        before = sort.file_manifest(self.inbox)
        with patch.object(final, '_write_zip', side_effect=OSError('disk full')):
            self.ingest()
        self.assertEqual(before, sort.file_manifest(self.inbox))
        self.assertFalse(final._state()['finalized'])
        self.ingest()
        self.assertEqual(2, len(list(self.library.rglob('*.flac'))), self.log.getvalue())
        receipt, = final._state()['finalized'].values()
        final._validate_archives(receipt)
        self.assertEqual(3, sum(map(len, receipt['source_claims'].values())))
        self.assertFalse(list(self.inbox.rglob('*.flac')))
        after = sort.file_manifest(self.library)
        self.ingest()
        self.assertEqual(after, sort.file_manifest(self.library))

    def test_verification_retires_both_originals_and_delivers_only_two_tracks(self):
        self.release('r', 'Sky', 'Band', ["Don't Go", 'Signal'])
        self.tone('A-Main.flac', "Don't Go")
        self.tone('Extra.flac', 'Don’t Go', effect='volume=0.65')
        self.song('Purchase', 'Finale.flac', 'Sky', 'Band', 'Signal', 'r-2', '2/2')
        self.tokens.update({'A-Main.flac': 'r-1', 'Extra.flac': 'unwanted'})
        self.ingest()
        self.assertEqual(len(list(self.library.rglob('*.flac'))), 2, self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()))
        self.assertFalse(list(self.inbox.rglob('*.flac')))
        receipt, = final._state()['finalized'].values()
        self.assertEqual(sum(map(len, receipt['source_claims'].values())), 3)
        final._validate_archives(receipt)
