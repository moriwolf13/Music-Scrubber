"""Stream checks shared by backup migration, duplicate detection and export."""
import hashlib
from pathlib import Path
import subprocess

from mutagen import File
from mutagen.flac import FLAC
from mutagen.mp3 import HeaderNotFoundError


def open_audio(path, *, easy=False):
    """Use the FLAC reader for named FLACs, including files with ID3 tags."""
    if isinstance(path, (str, Path)) and Path(path).suffix.lower() == '.flac':
        return FLAC(path)
    try:
        return File(path, easy=easy)
    except HeaderNotFoundError:
        # An anonymous descriptor has no filename hint. Mutagen can mistake
        # leading ID3 metadata for an MP3 even when the payload is FLAC.
        if not hasattr(path, 'seek'):
            raise
        path.seek(0)
        return FLAC(path)


def checked_hash(path, command, *, timeout):
    """A decoder retry is valid only when FLAC proves every sample."""
    import audio
    path = Path(path)
    before = audio._file_revision(path)
    result = subprocess.run(command, input=b'', capture_output=True, timeout=timeout)
    if result.returncode and audio._verified_flac_samples(path):
        retry = list(command)
        pos = retry.index('-xerror')
        retry[pos:pos + 1] = ['-f', 'flac']
        result = subprocess.run(retry, input=b'', capture_output=True, timeout=timeout)
    if before != audio._file_revision(path):
        raise RuntimeError('File changed during audio verification.')
    result.check_returncode()
    return result


def flac_digest(stream):
    marker = stream.read(4)
    # A leading ID3 tag is legal on older FLAC downloads. Skip only a
    # well-formed synchsafe length followed by an actual FLAC signature.
    if marker[:3] == b'ID3':
        tail = stream.read(6)
        if len(tail) != 6 or any(n > 127 for n in tail[2:]):
            return None
        length = sum(value << shift for value, shift in zip(tail[2:], (21, 14, 7, 0)))
        if length > 32 * 1024**2:
            return None
        stream.seek(10 + length)
        marker = stream.read(4)
    if marker != b'fLaC':
        return None
    digest = hashlib.sha256()
    for index in range(1024):
        header = stream.read(4)
        if len(header) != 4:
            return None
        length = int.from_bytes(header[1:], 'big')
        kind = header[0] & 127
        if index == 0:
            if kind != 0 or length != 34:
                return None
            digest.update(stream.read(34))
        elif kind not in range(1, 7):
            return None
        else:
            while length:
                chunk = stream.read(min(1024 * 1024, length))
                if not chunk:
                    return None
                length -= len(chunk)
        if header[0] & 128:
            start = stream.read(2)
            if len(start) != 2 or start[0] != 255 or start[1] & 254 != 248:
                return None
            digest.update(start)
            for data in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(data)
            return digest.digest()
    return None


def mp3_digest(stream):
    """Hash every complete Layer III frame. Only ignore bounded ID3 tags.

    Keep the Xing/LAME frame, including gapless information. An unexpected
    boundary, free-format header or unknown trailer leaves the copy protected.
    """
    lead = stream.read(4)
    if lead[:3] == b'ID3':
        tail = stream.read(6)
        if lead[3] not in (2, 3, 4) or len(tail) != 6 or any(x > 127 for x in tail[2:]):
            return None
        size = sum(x << n for x, n in zip(tail[2:], (21, 14, 7, 0)))
        if size > 32 * 1024**2:
            return None
        stream.seek(10 + size)
        lead = stream.read(4)
    sha = hashlib.sha256()
    count = 0
    while lead:
        if lead[:3] == b'TAG' and len(lead) == 4 and len(stream.read(125)) == 124:
            break
        if len(lead) != 4 or lead[0] != 255 or lead[1] & 0xe6 != 0xe2:
            return None
        version = (lead[1] >> 3) & 3
        bitrate, rate = lead[2] >> 4, (lead[2] >> 2) & 3
        if version == 1 or bitrate in (0, 15) or rate == 3:
            return None
        hz = (44100, 48000, 32000)[rate] >> {3: 0, 2: 1, 0: 2}[version]
        if version == 3:
            kbps = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)[bitrate]
        else:
            kbps = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)[bitrate]
        length = (144000 if version == 3 else 72000) * kbps // hz + ((lead[2] >> 1) & 1)
        body = stream.read(length - 4)
        if len(body) != length - 4:
            return None
        sha.update(lead + body)
        count += 1
        lead = stream.read(4)
    return sha.digest() if count >= 2 else None


def encoded_digest(name, stream):
    suffix = Path(name).suffix.lower()
    if suffix == '.mp3':
        return mp3_digest(stream)
    if suffix == '.flac':
        return flac_digest(stream)
    return None
