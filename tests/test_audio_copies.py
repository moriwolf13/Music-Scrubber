"""Audio comparisons are limited to plausible copies during Auto-Ingest."""
from array import array
import hashlib
from io import BytesIO
from pathlib import Path
from random import Random
import subprocess
from threading import Event
from unittest.mock import patch

from mutagen.flac import FLAC

import audio
import mixie_finalizer as final
import mixie_staging as stage
import sort
import tag
from ingest import fingerprints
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
