"""One current, portable ZIP for each Music Library album.

Only library bytes enter this writer. The manifest travels with the music.
The live ZIP stays in place until its replacement passes a complete readback.
"""
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import zipfile

import mixie_archive_layout as layout
import mixie_progress as progress
import sort

MANIFEST = 'mixie-archive-manifest.json'
EXTRAS = '.mixie-loose'
RESERVE = 64 * 1024 ** 2


def require_space(folder, size, members):
    # Allow for incompressible data, ZIP headers, a manifest and remaining
    # transaction records. Never count the old ZIP as available space.
    need = size + size // 100 + members * 4096 + RESERVE
    free = shutil.disk_usage(folder).free
    if need > free:
        raise RuntimeError(f'Insufficient space on {folder}. Need {need:,} bytes, have {free:,}. '
                           'Existing backups and pending inputs are intact.')


def _stamp(path):
    item = layout.regular(path)
    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns


def inspect_zip(path, *, artist=None, album=None):
    """Read all member bytes, including the index, before trusting a managed ZIP."""
    stamp = _stamp(path)
    inventory = sort.zip_manifest(path)
    with zipfile.ZipFile(path) as saved:
        if MANIFEST not in inventory or saved.getinfo(MANIFEST).file_size > 32 * 1024**2:
            raise ValueError(f'Unrecognized library backup. Kept {path}')
        descriptor = json.loads(saved.read(MANIFEST))
        compressed = all(m.compress_type == zipfile.ZIP_DEFLATED for m in saved.infolist())
    files = {n: h for n, h in inventory.items() if n != MANIFEST}
    if (not files or not isinstance(descriptor, dict) or descriptor.get('version') != 1
            or descriptor.get('type') != 'corrected_library' or descriptor.get('sha256') != files
            or descriptor.get('artist') != (artist or path.parent.name)
            or descriptor.get('album') != (album or path.stem) or _stamp(path) != stamp):
        raise ValueError(f'Invalid or changed library backup. Kept {path}')
    return inventory, compressed, stamp


def _check_files(files):
    with progress.phase('Checking library files', len(files), sum(p.stat().st_size for p, _ in files.values())) as meter:
        for name, (path, digest) in files.items():
            if meter:
                meter.begin(name)
            if path.is_symlink() or not path.is_file() or sort.file_checksum(path).hex() != digest:
                raise RuntimeError(f'Library file changed during backup: {path}')
            if meter:
                meter.done()


def publish(root, artist, album, files, *, existing_only=False):
    import archive
    if Path(root) != Path(archive.backup_folder) or Path(root).name != '.backups':
        raise ValueError('Library ZIPs must stay in the configured .backups folder.')
    library = sort._safe_directory(sort.music_library_folder)
    if (not all(sort._safe_name(n) for n in (artist, album)) or not files or MANIFEST in files):
        raise ValueError('Unsafe or reserved album or member name.')
    folder = sort._safe_directory(root / 'Library' / artist, create=not existing_only)
    path = folder / (album + '.zip')
    hashes = {}
    for member, (source, digest) in sorted(files.items()):
        if (not source.is_relative_to(library) or '..' in source.parts
                or not all(sort._safe_name(part) for part in member.split('/'))
                or source.is_symlink() or not source.is_file()):
            raise ValueError(f'Unsafe library member: {source}')
        sort._safe_directory(source.parent)
        if artist != EXTRAS and source != library / artist / album / member:
            raise ValueError(f'Album path differs from library: {source}')
        hashes[member] = digest
    document = dict(version=1, type='corrected_library', artist=artist, album=album, sha256=hashes)
    raw = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    expected = {**hashes, MANIFEST: hashlib.sha256(raw).hexdigest()}
    before = None
    if os.path.lexists(path):
        old, compressed, before = inspect_zip(path)
        if old == expected and (compressed or existing_only):
            _check_files(files)
            digest = sort.file_checksum(path).hex()
            if _stamp(path) != before:
                raise RuntimeError('Library ZIP changed during verification.')
            return str(path), digest, expected
        if old.keys() - expected.keys():
            raise RuntimeError(f'Library is missing backed-up files. Kept {path} for comparison.')
    if existing_only:
        raise RuntimeError('The verified revision needs a current album backup. Retry backup / cleanup.')
    size = sum(p.stat().st_size for p, _ in files.values())
    require_space(folder, size + len(raw), len(files))
    fd, tmp = tempfile.mkstemp(prefix='.mixie-library-', suffix='.tmp', dir=folder)
    temporary = Path(tmp)
    try:
        with os.fdopen(fd, 'wb') as stream:
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9,
                                 allowZip64=True) as saved:
                saved.writestr(MANIFEST, raw)
                with progress.phase('Compressing library ZIP', len(files), size) as meter:
                    for name, (source, _) in sorted(files.items()):
                        progress.write_member(saved, source, name, meter)
            stream.flush()
            os.fsync(stream.fileno())
        if sort.zip_manifest(temporary) != expected:
            raise RuntimeError(f'ZIP verification failed for {album}. Existing backup retained.')
        _check_files(files)
        digest = sort.file_checksum(temporary).hex()
        ready = _stamp(temporary)
        if before is None:
            layout.rename_noreplace(temporary, path)
        else:
            if _stamp(path) != before:
                raise RuntimeError('Library ZIP changed before replacement.')
            os.replace(temporary, path)
        sort._sync_directory(folder)
        if _stamp(path)[:4] != ready[:4] or sort.file_checksum(path).hex() != digest:
            raise RuntimeError('Published library ZIP no longer verifies.')
    finally:
        temporary.unlink(missing_ok=True)
    return str(path), digest, expected


def groups(library, hashes):
    """Keep disc subfolders and artwork. Preserve root and artist-level files too."""
    albums = defaultdict(dict)
    for relative, digest in hashes.items():
        parts = Path(relative).parts
        if parts[0] == EXTRAS:
            raise ValueError(f'{EXTRAS} is reserved for loose library files.')
        if len(parts) >= 3:
            artist, album, *rest = parts
            key, member = (artist, album), '/'.join(rest)
        else:
            key, member = (EXTRAS, 'Library files'), relative
        albums[key][member] = library / relative, digest
    return albums


def backup_library(*, expected=None):
    """Incremental sweep under the ingest lock. Return the verified live inventory."""
    import mixie_finalizer as final
    import mixie_events
    root = final._root()
    library = sort._safe_directory(sort.music_library_folder)
    if final._state()['active']:
        raise RuntimeError('Finish pending cleanup before updating library backups.')
    with progress.task('Music Library', 'Library backup'):
        hashes = sort.file_manifest(library)
        if not hashes or (expected is not None and hashes != expected):
            raise RuntimeError('Music Library is empty or changed during backup.')
        albums = groups(library, hashes)
        for index, ((artist, album), files) in enumerate(sorted(albums.items()), 1):
            print(f'[{index}/{len(albums)}] {artist} / {album}', flush=True)
            mixie_events.emit('backup_album', album=album, scope='Library backup')
            with progress.task(album, 'Library backup'):
                publish(root, artist, album, files)
        if sort.file_manifest(library) != hashes:
            raise RuntimeError('Library changed during backup. Run Backup Library again.')
        print(f'Verified {len(hashes)} files in {len(albums)} ZIPs under {root / "Library"}', flush=True)
        return hashes
