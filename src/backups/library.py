"""One current, portable ZIP for each Music Library album.

Only library bytes enter this writer. The manifest travels with the music.
The live ZIP stays in place until its replacement passes a complete readback.
"""
from collections import defaultdict, deque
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
RETAINED = 'Retained'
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


def inspect_zip(path, *, artist=None, album=None, retained=False):
    """Read all member bytes, including the index, before trusting a managed ZIP."""
    stamp = _stamp(path)
    inventory = sort.zip_manifest(path)
    with zipfile.ZipFile(path) as saved:
        if MANIFEST not in inventory or saved.getinfo(MANIFEST).file_size > 32 * 1024**2:
            raise ValueError(f'Unrecognized library backup. Kept {path}')
        descriptor = json.loads(saved.read(MANIFEST))
        compressed = all(m.compress_type == zipfile.ZIP_DEFLATED for m in saved.infolist())
    files = {n: h for n, h in inventory.items() if n != MANIFEST}
    if retained:
        album = descriptor.get('album') if isinstance(descriptor, dict) else None
        if not sort._safe_name(album) or path.name != _retained_name(album, inventory[MANIFEST]):
            raise ValueError(f'Unexpected retained ZIP name. Kept {path}')
    if (not files or not isinstance(descriptor, dict) or descriptor.get('version') != 1
            or descriptor.get('type') != 'corrected_library' or descriptor.get('sha256') != files
            or descriptor.get('artist') != (artist or path.parent.name)
            or descriptor.get('album') != (album or path.stem) or _stamp(path) != stamp):
        raise ValueError(f'Invalid or changed library backup. Kept {path}')
    return inventory, compressed, stamp


def _retained_name(album, digest):
    # Allow room for the suffix even when an old album name is near NAME_MAX.
    base = album.encode('utf-8')[:215].decode('utf-8', 'ignore')
    return f'{base}--{digest[:24]}.zip'


def _compare_names(previous, current):
    """Pair each vanished member with at most one new name in this album."""
    added = defaultdict(deque)
    for name in sorted(current.keys() - previous.keys()):
        added[current[name]].append(name)
    renamed, unmatched = [], []
    for name in sorted(previous.keys() - current.keys()):
        candidates = added[previous[name]]
        if candidates:
            renamed.append((name, candidates.popleft()))
        else:
            unmatched.append(name)
    return renamed, unmatched


def _retagged_tracks(archive, previous, files, renamed, unmatched):
    """Pair new names by identical encoded frames when a tag edit changed the file hash."""
    from media.streams import encoded_digest
    candidates = [name for name in unmatched if name.lower().endswith(('.flac', '.mp3'))]
    if not candidates:
        return []
    used = {target for _, target in renamed}
    new = defaultdict(deque)
    for name in sorted(files.keys() - previous.keys() - used):
        if name.lower().endswith(('.flac', '.mp3')):
            with files[name][0].open('rb') as stream:
                checksum = encoded_digest(name, stream)
            if checksum:
                new[checksum].append(name)
    pairs = []
    if new:
        with zipfile.ZipFile(archive) as saved:
            for name in candidates:
                with saved.open(name) as stream:
                    checksum = encoded_digest(name, stream)
                if new.get(checksum):
                    pairs.append((name, new[checksum].popleft()))
    return pairs


def _retain_previous(root, path, previous, before, replacement):
    """Move a conflicting ZIP only after its replacement has passed readback."""
    folder = sort._safe_directory(root / RETAINED / path.parent.name, create=True)
    kept = folder / _retained_name(path.stem, previous[MANIFEST])
    if os.path.lexists(kept):
        saved, _, stamp = inspect_zip(kept, retained=True)
        if saved != previous or _stamp(path) != before or _stamp(kept) != stamp:
            raise RuntimeError(f'Conflicting retained archive. Kept both existing ZIPs for {path.stem}.')
        # An earlier pass already protected exactly these members.
        os.replace(replacement, path)
        return kept
    if _stamp(path) != before:
        raise RuntimeError('Library ZIP changed before retention.')
    layout.rename_noreplace(path, kept)
    try:
        if _stamp(kept)[:4] != before[:4]:
            raise RuntimeError(f'Prior ZIP changed during retention. Check {kept}')
        sort._sync_directory(folder)
        layout.rename_noreplace(replacement, path)
    except BaseException:
        if not os.path.lexists(path):
            layout.rename_noreplace(kept, path)
            sort._sync_directory(path.parent)
            sort._sync_directory(folder)
        raise
    return kept


def _check_files(files):
    with progress.phase('Checking library files', len(files), sum(p.stat().st_size for p, _ in files.values())) as meter:
        for name, (path, digest) in files.items():
            if meter:
                meter.begin(name)
            if path.is_symlink() or not path.is_file() or sort.file_checksum(path).hex() != digest:
                raise RuntimeError(f'Library file changed during backup: {path}')
            if meter:
                meter.done()


def publish(root, artist, album, files, *, existing_only=False, grouped_copies=None, require_match=False):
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
    renamed, unmatched, retagged = [], [], []
    kept = None
    if os.path.lexists(path):
        old, compressed, before = inspect_zip(path)
        if require_match and old != expected:
            raise RuntimeError(f'Unexpected ZIP during artist folder repair. Kept {path}')
        if grouped_copies and old != expected:
            prior = {k:v for k,v in old.items() if k != MANIFEST}
            if prior != {**hashes, **grouped_copies} or hashes.keys() & grouped_copies.keys():
                raise RuntimeError('The previous backup differs from the grouped album.')
        if old == expected and (compressed or existing_only):
            _check_files(files)
            digest = sort.file_checksum(path).hex()
            if _stamp(path) != before:
                raise RuntimeError('Library ZIP changed during verification.')
            return str(path), digest, expected
        renamed, unmatched = _compare_names(old, expected)
        retagged = _retagged_tracks(path, old, files, renamed, unmatched)
        matched = {source for source, _ in retagged}
        unmatched = [name for name in unmatched if name not in matched]
    elif grouped_copies:
        raise RuntimeError('Missing previous backup for grouped album.')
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
        elif unmatched:
            kept = _retain_previous(root, path, old, before, temporary)
        else:
            if _stamp(path) != before:
                raise RuntimeError('Library ZIP changed before replacement.')
            os.replace(temporary, path)
        sort._sync_directory(folder)
        if _stamp(path)[:4] != ready[:4] or sort.file_checksum(path).hex() != digest:
            raise RuntimeError('Published library ZIP no longer verifies.')
    finally:
        temporary.unlink(missing_ok=True)
    for source, target in renamed:
        print(f'  Identical bytes under a new name: {source} -> {target}', flush=True)
    for source, target in retagged:
        print(f'  Verified FLAC recording under a new name: {source} -> {target}', flush=True)
    if kept:
        print(f'  Previous ZIP kept for comparison: {kept}', flush=True)
        for name in unmatched:
            if not grouped_copies or name not in grouped_copies:
                print(f'  No exact match in this album: {name}', flush=True)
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


def report_retained(root):
    paths = [p for p in layout._files(root / RETAINED) if p.suffix == '.zip']
    if paths:
        size = sum(p.stat().st_size for p in paths)
        print(f'Kept for comparison: {len(paths)} older ZIP(s), {size / 1024**3:.2f} GiB '
              f'in {root / RETAINED}. Cleanup requires verified recording matches.', flush=True)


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
        failures = []
        for index, ((artist, album), files) in enumerate(sorted(albums.items()), 1):
            print(f'[{index}/{len(albums)}] {artist} / {album}', flush=True)
            mixie_events.emit('backup_album', album=album, scope='Library backup')
            with progress.task(album, 'Library backup'):
                try:
                    publish(root, artist, album, files)
                except (ValueError, RuntimeError, zipfile.BadZipFile) as error:
                    # An album conflict must not prevent unrelated albums from
                    # getting backups. Real filesystem I/O failures stop the run.
                    failures.append((artist, album, error))
                    print(f'  Backup deferred for {artist} / {album}: {error}', flush=True)
        if sort.file_manifest(library) != hashes:
            raise RuntimeError('Library changed during backup. Run Backup Library again.')
        report_retained(root)
        if failures:
            print(f'Backup incomplete. Verified {len(albums)-len(failures)} of {len(albums)} ZIPs. '
                  'Resolve these albums before retiring backups:', flush=True)
            for artist, album, error in failures:
                print(f'  {artist} / {album}: {error}', flush=True)
            raise failures[0][2]
        print(f'Verified {len(hashes)} files in {len(albums)} ZIPs under {root / "Library"}', flush=True)
        return hashes
