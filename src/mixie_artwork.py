"""GUI-independent artwork validation, conversion, and immutable review snapshots."""
from io import BytesIO
from dataclasses import dataclass
from pathlib import Path
import hashlib
import os
import stat
import tempfile

from PIL import Image, ImageChops, ImageOps, ImageStat

MAX_BYTES = 20_000_000
MAX_PIXELS = 60_000_000


def bounded_decode(image):
    """Decode oversized JPEGs at reduced resolution without rewriting source art."""
    pixels = image.width * image.height
    if pixels > MAX_PIXELS and image.format == 'JPEG' and pixels <= 85_000_000:
        image.draft('RGB', (1800, 1800))
    if min(image.size) < 16 or image.width * image.height > MAX_PIXELS:
        raise ValueError('Artwork image dimensions are unsupported.')


def normalized_image(data):
    """Return (JPEG/PNG bytes, MIME); convert WebP without touching the original."""
    if not isinstance(data, bytes) or not data or len(data) > MAX_BYTES:
        raise ValueError("Artwork must be a nonempty image under 20 MB.")
    with Image.open(BytesIO(data)) as image:
        bounded_decode(image)
        if getattr(image, "n_frames", 1) > 1:
            raise ValueError("Animated artwork is not accepted.")
        if image.format not in ("JPEG", "PNG", "WEBP"):
            raise ValueError("Only JPEG, PNG or WebP album artwork is accepted.")
        original_format = image.format
        image.load()
        if original_format != "WEBP":
            return data, "image/jpeg" if original_format == "JPEG" else "image/png"
        # Rockbox uses an ordinary JPEG/PNG; original user-supplied WebP remains intact.
        converted = ImageOps.exif_transpose(image).convert("RGB")
        output = BytesIO()
        converted.save(output, format="JPEG", quality=93, optimize=True)
        result = output.getvalue()
        if len(result) > MAX_BYTES:
            raise ValueError("Converted WebP artwork exceeds 20 MB.")
        return result, "image/jpeg"


def preview_cover(album, root):
    """Show a readable local front image without interpreting it as a tagging decision."""
    from mutagen import MutagenError
    from media.streams import open_audio as File
    priority = {'cover': 0, 'front': 1, 'folder': 2}
    if root is not None and Path(root).is_dir() and not Path(root).is_symlink():
        for path in sorted(Path(root).iterdir(), key=lambda p: (priority.get(p.stem.casefold(), 9), p.name)):
            if (path.stem.casefold() not in priority or path.suffix.lower() not in ('.jpg','.jpeg','.png','.webp')
                    or path.is_symlink() or not path.is_file()):
                continue
            try:
                if path.stat().st_size <= MAX_BYTES and (item := _usable(path.read_bytes(), path)):
                    return item
            except OSError:
                continue
    for row in album.get('tracks', ()):
        path = Path(row['path'])
        if path.is_symlink() or not path.is_file():
            continue
        try:
            for frame in cover_frames(pictures(File(path))):
                if item := _usable(frame.data, 'Embedded cover in ' + path.name):
                    return item
        except (OSError, ValueError, MutagenError):
            continue
    return None


def stage_thumbnail(album, root):
    import base64
    item = preview_cover(album, root)
    if not item:
        return None
    with Image.open(BytesIO(item['data'])) as source:
        bounded_decode(source)
        source.thumbnail((256, 256))
        image = ImageOps.exif_transpose(source).convert('RGB')
        buf = BytesIO()
        image.save(buf, format='JPEG', quality=86)
        return base64.b64encode(buf.getvalue()).decode('ascii')


def snapshot_artwork(data, *, root):
    """Save a content-addressed review copy, refusing symlinked/altered objects."""
    normalized, mime = normalized_image(data)
    root = Path(root).absolute()
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError("Unsafe managed artwork folder.")
    root.mkdir(mode=0o700, parents=False, exist_ok=True)
    digest = hashlib.sha256(normalized).hexdigest()
    target = root / (digest + (".png" if mime == "image/png" else ".jpg"))
    if target.is_symlink():
        raise ValueError("Unsafe artwork snapshot link.")
    if target.exists():
        metadata = target.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size != len(normalized) or target.read_bytes() != normalized:
            raise ValueError("Managed artwork snapshot has changed.")
    else:
        fd, temporary = tempfile.mkstemp(prefix=".cover-", dir=root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(normalized)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return {"kind": "review_artwork_file", "path": str(target),
            "sha256": digest, "mime": mime, "status": "pending_application"}


def pictures(handle):
    from mutagen.flac import FLAC
    from mutagen.id3 import ID3
    if isinstance(handle, FLAC):
        return handle.pictures
    if isinstance(getattr(handle, 'tags', None), ID3):
        return handle.tags.getall('APIC')
    return []


def cover_frames(frames):
    # Many stores use APIC "Other" for the only embedded cover. Explicit
    # booklet/back/disc images can coexist with a newly added front.
    return [p for p in frames if p.type == 3 and p.data] or [
        p for p in frames if p.type == 0 and p.data]


def picture_inventory(handle):
    from mutagen.flac import Picture
    def entry(p):
        if isinstance(p, Picture):
            return ('FLAC', hashlib.sha256(p.write()).hexdigest())
        return ('APIC', int(p.type), int(p.encoding), p.mime, p.desc, hashlib.sha256(p.data).hexdigest())
    return sorted(entry(p) for p in pictures(handle))


@dataclass
class _Front:
    ratio: float
    quality: tuple
    preview: Image.Image


def _front(data):
    """Keep a small oriented preview and rank the original, even for a large JPEG."""
    if not data or len(data) > MAX_BYTES:
        return None
    try:
        with Image.open(BytesIO(data)) as image:
            pixels = image.width * image.height
            bounded_decode(image)
            if image.format not in ('PNG', 'JPEG') or getattr(image, 'n_frames', 1) != 1:
                return None
            # For equal resolution prefer lossless, then finer JPEG quantization.
            # File size is unreliable because it includes EXIF and other metadata.
            tables = getattr(image, 'quantization', {})
            quality = (pixels, image.format == 'PNG', -sum(tables.get(0, [])))
            image.thumbnail((512, 512), Image.Resampling.LANCZOS)
            upright = ImageOps.exif_transpose(image)
            preview = upright.convert('RGBA').resize((192, 192), Image.Resampling.LANCZOS)
            return _Front(upright.width / upright.height, quality, preview)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _equivalent(a, b):
    """Only consolidate front covers. A changed corner or transparency matters."""
    if a is None or b is None or abs(a.ratio / b.ratio - 1) > .01:
        return False
    difference = ImageChops.difference(a.preview, b.preview)
    if difference.getchannel('A').getbbox():
        return False
    rgb = difference.convert('RGB')
    if not rgb.getbbox():
        return True
    if max(ImageStat.Stat(rgb).mean) > 3:
        return False
    # A global average alone can miss stickers, logos and alternate text.
    tiles = rgb.resize((16, 16), Image.Resampling.BOX)
    return max(high for _, high in tiles.getextrema()) <= 10


def _read_front(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        return None
    return path.read_bytes()


def compare_front_files(incoming, existing):
    """Return None for unreadable art, 'different', 'better' or 'same' otherwise."""
    a, b = (_front(_read_front(Path(path))) for path in (incoming, existing))
    if a is None or b is None:
        return None
    if not _equivalent(a, b):
        return 'different'
    return 'better' if a.quality > b.quality else 'same'


def consolidate_fronts(selected, assets, *, locked=False):
    """Keep the best encoding of the chosen cover and leave other assets intact."""
    extras = []
    best = selected
    reference = winner = None
    for asset in sorted(assets, key=lambda a: a['relative_path']):
        relative = Path(asset['relative_path'])
        if (relative.stem.casefold() not in ('cover', 'front', 'folder')
                or relative.suffix.lower() not in ('.jpg', '.jpeg', '.png')
                or len(relative.parts) > 1 and relative.parent.name.casefold() != 'original artwork'):
            extras.append(asset)
            continue
        path = Path(asset['path'])
        data = _read_front(path)
        if data == selected['data'] or data == best['data']:
            continue
        if reference is None:
            reference = winner = _front(selected['data'])
        candidate = _front(data)
        if not _equivalent(reference, candidate):
            extras.append(asset)
        elif not locked and candidate.quality > winner.quality:
            best = _usable(data, path)
            winner = candidate
    return best, extras


def _same_image(left, right):
    if left['data'] == right['data']:
        return True
    def thumbnail(data):
        with Image.open(BytesIO(data)) as im:
            bounded_decode(im)
            im.thumbnail((256, 256), Image.Resampling.LANCZOS)
            rgb = ImageOps.exif_transpose(im).convert('RGB')
            return rgb.width / rgb.height, rgb.resize((96, 96), Image.Resampling.LANCZOS)
    a, first = thumbnail(left['data'])
    b, second = thumbnail(right['data'])
    return abs(a/b - 1) <= .03 and sum(ImageStat.Stat(ImageChops.difference(first, second)).mean)/3 <= 6


def _usable(data, source):
    try:
        result, mime = normalized_image(data)
        return {'data':result, 'mime':mime, 'source':str(source)}
    except (ValueError, OSError, Image.DecompressionBombError):
        return None


def local_cover(album, root):
    """Choose a folder image and a donor for empty tracks. Existing pictures are never edit targets."""
    from collections import Counter
    from media.streams import open_audio as File
    loose = []
    priority = {'cover':0, 'front':1, 'folder':2}
    if root is not None:
        files = sorted(Path(root).iterdir(), key=lambda p: (priority.get(p.stem.casefold(), 9), p.name))
        for path in files:
            if path.stem.casefold() not in priority or path.suffix.lower() not in ('.png','.jpg','.jpeg','.webp'):
                continue
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
                continue
            candidate = _usable(path.read_bytes(), path)
            if candidate:
                loose.append(candidate)
    votes, locations, missing = Counter(), {}, []
    paths = sorted(Path(row['path']) for row in album.get('tracks', ()))
    for path in paths:
        frames = cover_frames(pictures(File(path)))
        if not frames:
            missing.append(path.name)
        seen = set()
        for index, frame in enumerate(frames):
            key = hashlib.sha256(frame.data).digest()
            if key not in seen:
                votes[key] += 1
                locations.setdefault(key, (path, index))
                seen.add(key)
    if loose and (not missing or all(_same_image(loose[0], art) for art in loose[1:])):
        selected = loose[0]
        if votes:
            digest, _ = votes.most_common(1)[0]
            if digest != hashlib.sha256(selected['data']).digest():
                path, index = locations[digest]
                data = cover_frames(pictures(File(path)))[index].data
                embedded, supplied = _front(data), _front(selected['data'])
                if _equivalent(embedded, supplied) and embedded.quality >= supplied.quality:
                    selected = _usable(data, f'Embedded cover in {path.name}')
        return selected, missing
    covered = len(paths) - len(missing)
    for digest, count in votes.most_common():
        if missing and (count * 2 <= covered or sum(v == count for v in votes.values()) != 1):
            break
        path, index = locations[digest]
        frame = cover_frames(pictures(File(path)))[index]
        donor = _usable(frame.data, f'Embedded cover in {path.name}')
        if donor:
            if not loose:
                return donor, missing
            for item in loose:
                if _same_image(item, donor):
                    return item, missing
    # Two retailers may encode the same cover at different resolutions. A
    # visual tie-break only fills blanks if every embedded alternative agrees.
    if missing and votes:
        reference = None
        for path,index in locations.values():
            frame = cover_frames(pictures(File(path)))[index]
            donor = _usable(frame.data, f'Embedded cover in {path.name}')
            if donor is None or reference and not _same_image(reference,donor):
                return None, missing
            if reference is None:
                reference = donor
        if reference:
            if not loose:
                return reference, missing
            return next((a for a in loose if _same_image(a,reference)),None), missing
    return None, missing
