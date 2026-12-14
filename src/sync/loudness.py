"""Track ReplayGain for device copies. FFmpeg measures, Mutagen only writes tags."""
from __future__ import annotations

import json
import math
import os
import subprocess

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX

from sync.devices import read_state, write_state

# Change this key when the target or the measurement algorithm changes.
VERSION = 'track-lufs-18-tp-1-v1'
CACHE = 'loudness.json'
FIELDS = ('REPLAYGAIN_TRACK_GAIN', 'REPLAYGAIN_TRACK_PEAK')


def measure(path, check, *, verified_flac=False):
    # The filter's output is discarded. Only the statistics of its input matter.
    args = ['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-v', 'info',
            '-protocol_whitelist', 'file,pipe', '-xerror', '-i', str(path),
            '-map', '0:a:0', '-af', 'loudnorm=I=-18:TP=-1:LRA=11:print_format=json',
            '-f', 'null', '-']
    if verified_flac:
        i = args.index('-xerror')
        args[i:i + 1] = ['-f', 'flac']
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={**os.environ, 'LC_ALL': 'C'}) as job:
        try:
            while True:
                check()
                try:
                    _, log = job.communicate(timeout=.3)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if job.poll() is None:
                job.kill()
                job.communicate()
    if job.returncode:
        from audio import _verified_flac_samples
        if not verified_flac and _verified_flac_samples(path):
            return measure(path, check, verified_flac=True)
        raise ValueError('FFmpeg could not measure the track. No replacement made.')
    try:
        data, _ = json.JSONDecoder().raw_decode(log[log.rindex(b'{'):].decode('utf-8', 'replace'))
        loudness, peak = float(data['input_i']), float(data['input_tp'])
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError('Invalid loudness analysis.') from exc
    # Silence and very short tracks can be below the EBU gating threshold.
    if peak == -math.inf and loudness == -math.inf:
        return 0., 0.
    if not math.isfinite(peak) or (not math.isfinite(loudness) and loudness != -math.inf):
        raise ValueError('Non-finite loudness measurement.')
    gain = -18 - loudness if math.isfinite(loudness) else 0.
    return min(gain, -1 - peak), 10 ** (peak / 20)


class Measurements:
    """A bounded, metadata-only cache keyed by the exact input bytes."""
    def __init__(self):
        self.entries = None
        self.dirty = 0

    def tags(self, path, sha, control, progress):
        if self.entries is None:
            saved = read_state(CACHE, {})
            self.entries = saved.get('entries') if saved.get('method') == VERSION else {}
            if not isinstance(self.entries, dict):
                self.entries = {}
        result = self.entries.get(sha)
        if not (isinstance(result, list) and len(result) == 2 and
                all(isinstance(n, (int, float)) and math.isfinite(n) for n in result)
                and -150 <= result[0] <= 60 and 0 <= result[1] <= 100):
            progress('Measuring loudness', 0, 1, path.name)
            result = list(measure(path, control.check))
            self.entries[sha] = result
            self.dirty += 1
            if self.dirty >= 20:
                self.save()
        return dict(zip(FIELDS, (f'{result[0]:+.2f} dB', f'{result[1]:.8f}')))

    def save(self):
        if self.dirty:
            if len(self.entries) > 50000:
                self.entries = dict(list(self.entries.items())[-50000:])
            write_state(CACHE, dict(method=VERSION, entries=self.entries))
            self.dirty = 0


def write(audio, values):
    if audio.tags is None:
        audio.add_tags()
    if isinstance(audio, FLAC):
        audio.tags.update({k: [v] for k, v in values.items()})
    elif isinstance(audio.tags, ID3):
        for frame in audio.tags.getall('TXXX'):
            if frame.desc.upper() in values:
                del audio.tags[frame.HashKey]
        for name, value in values.items():
            audio.tags.add(TXXX(encoding=3, desc=name, text=[value]))
    else:
        raise ValueError('No supported ReplayGain tag format.')


def verify(audio, values):
    for k, v in values.items():
        if isinstance(audio.tags, ID3):
            got = [str(f) for f in audio.tags.getall('TXXX') if f.desc.upper() == k]
        else:
            got = audio.tags.get(k)
        if got != [v]:
            raise ValueError('ReplayGain verification failed.')
