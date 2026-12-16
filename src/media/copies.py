"""Check a suspected duplicate from start to finish without changing either file."""
from contextlib import ExitStack
import math
from operator import mul
import subprocess
import sys
import tempfile
from threading import Timer


MIN_CORRELATION = 0.99999
MAX_OFFSET_MS = 5


def _dot(left, right):
    if hasattr(math, 'sumprod'):
        return math.sumprod(left, right)
    return sum(map(mul, left, right))


def _offset(x, y, limit, channels):
    """Estimate one delay in whole frames using an energetic interior excerpt."""
    margin = limit * channels
    width = 512 * channels
    end = min(len(x), len(y)) - margin
    if not limit or end - margin < width:
        return 0
    starts = range(margin, end - width + 1, width)
    start = max(starts, key=lambda i: _dot(x[i:i+width], x[i:i+width]))
    probe = x[start:start+width]
    if not _dot(probe, probe):
        return 0

    def score(delay):
        i = start + delay * channels
        sample = y[i:i+width]
        energy = _dot(sample, sample)
        return _dot(probe, sample) / math.sqrt(energy) if energy else 0

    # Prefer the smallest shift on an exact tie (e.g. a periodic tone).
    return max(sorted(range(-limit, limit+1), key=abs), key=score)


def _quiet(data):
    """Only dither or silence may fall outside the shared recording."""
    return all(abs(v) <= .002 for v in memoryview(data).cast('f'))


def _same_signal(left, right, rate, channels):
    """Compare every channel at one fixed offset and gain, without time warping."""
    frame = channels * 4
    limit = rate * MAX_OFFSET_MS // 1000
    block = max(1, rate // 4) * frame
    window = max(1, rate // 50) * channels
    moments = []
    aligned = False
    while True:
        a, b = left.read(block), right.read(block)
        if len(a) % frame or len(b) % frame:
            return False
        if not a and not b:
            break
        if not aligned and not (_quiet(a) and _quiet(b)):
            delay = _offset(memoryview(a).cast('f'), memoryview(b).cast('f'), limit, channels)
            skip = abs(delay) * frame
            if not _quiet((b if delay > 0 else a)[:skip]):
                return False
            if delay > 0:
                b = b[skip:] + right.read(skip)
            elif delay < 0:
                a = a[skip:] + left.read(skip)
            aligned = True

        # A shift may leave a short unmatched tail, including across a block
        # boundary. Check all of it before accepting the common portion.
        if len(a) != len(b):
            size = min(len(a), len(b))
            tail, stream = (a[size:], left) if len(a) > size else (b[size:], right)
            tail += stream.read((limit + 1) * frame)
            if len(tail) % frame or len(tail) > limit * frame or not _quiet(tail):
                return False
            a, b = a[:size], b[:size]
        x, y = memoryview(a).cast('f'), memoryview(b).cast('f')
        for i in range(0, len(x), window):
            u, v = x[i:i+window], y[i:i+window]
            xx, yy, xy = _dot(u, u), _dot(v, v), _dot(u, v)
            if not all(map(math.isfinite, (xx, yy, xy))):
                return False
            moments.append((xx, yy, xy, len(u)))

    energy = math.fsum(m[0] for m in moments)
    other = math.fsum(m[1] for m in moments)
    cross = math.fsum(m[2] for m in moments)
    if not aligned or not energy or not other or cross < MIN_CORRELATION * math.sqrt(energy * other):
        return False
    gain = cross / energy
    if not 0.25 <= gain <= 4:
        return False
    # A high whole-song score can hide a brief edit. Test 20 ms at a time
    # with the same gain, allowing a low noise floor at fades and silent ends.
    noise = (1 + gain * gain) * 8e-8
    for xx, yy, xy, count in moments:
        error = gain * gain * xx - 2 * gain * xy + yy
        if error > max(0.0004 * yy, count * noise):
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
