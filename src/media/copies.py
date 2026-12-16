"""Check a suspected duplicate from start to finish without changing either file."""
from contextlib import ExitStack
import math
from operator import mul
import subprocess
import sys
import tempfile
from threading import Timer


def _dot(left, right):
    if hasattr(math, 'sumprod'):
        return math.sumprod(left, right)
    return sum(map(mul, left, right))


def _same_signal(left, right, rate, channels):
    """Allow one constant level change and small encoding noise, never a time shift."""
    frame = channels * 4
    block = max(1, rate // 4) * frame
    moments = []
    while True:
        a, b = left.read(block), right.read(block)
        if len(a) != len(b) or len(a) % frame:
            return False
        if not a:
            break
        x, y = memoryview(a).cast('f'), memoryview(b).cast('f')
        xx, yy, xy = _dot(x, x), _dot(y, y), _dot(x, y)
        if not all(map(math.isfinite, (xx, yy, xy))):
            return False
        moments.append((xx, yy, xy, len(x)))

    # Estimate gain across the entire song, then check every quarter second
    # against that same gain. A changed ending or a muted verse must fail.
    energy = sum(xx for xx, _, _, _ in moments)
    if not energy:
        return False
    gain = sum(xy for _, _, xy, _ in moments) / energy
    if not 0.25 <= gain <= 4:
        return False
    for xx, yy, xy, count in moments:
        error = gain * gain * xx - 2 * gain * xy + yy
        if error > max(0.0004 * yy, count * 1e-9):
            return False
    return True


def same_waveform(first, second, rate, channels):
    """Only called for a collision at one named album position, never a library sweep."""
    if channels not in (1, 2) or not 8000 <= rate <= 384000:
        return False
    codec = 'f32le' if sys.byteorder == 'little' else 'f32be'
    try:
        with ExitStack() as stack:
            errors = stack.enter_context(tempfile.TemporaryFile())
            decoders = []
            for path in (first, second):
                decoder = stack.enter_context(subprocess.Popen([
                    'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file,pipe',
                    '-i', str(path), '-map', '0:a:0', '-c:a', 'pcm_' + codec, '-f', codec, '-',
                ], stdout=subprocess.PIPE, stderr=errors))
                timer = Timer(180, decoder.kill)
                timer.start()
                stack.callback(timer.cancel)
                stack.callback(decoder.kill)
                decoders.append(decoder)
            # Drain the two pipes in lockstep. No decoded song is stored on disk.
            if not _same_signal(decoders[0].stdout, decoders[1].stdout, rate, channels):
                return False
            return all(decoder.wait() == 0 for decoder in decoders)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
