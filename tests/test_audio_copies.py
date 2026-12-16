"""Audio comparisons are limited to plausible copies during Auto-Ingest."""
from array import array
import hashlib
from io import BytesIO
from pathlib import Path
import subprocess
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
