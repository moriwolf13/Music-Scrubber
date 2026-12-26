"""CLI for library-only retests and recovery of older interrupted sessions."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys
import time
import tempfile
import zipfile

import archive
import mixie_finalizer as finalizer
import mixie_archive_layout as layout
import mixie_shared_originals as shared
import sort

ROOT = Path(__file__).resolve().parents[1]
BACKUP = ROOT / '.backups'
MARKER = ROOT / '.mixie-retest-in-progress.json'
SESSIONS = ROOT / '.mixie-retest-sessions'
STATE_NAMES = ('.verified_imports.json', '.needs_review.json',
               '.completed_reviews.json', '.retired_reviews.json',
               '.retired_import_receipts.json')
RESET_VALUES = {
    '.verified_imports.json': {'version': 1, 'entries': {}},
    '.needs_review.json': {'version': 1, 'issues': []},
    '.completed_reviews.json': {'version': 1, 'entries': {}},
    '.retired_reviews.json': {'version': 1, 'issues': []},
    '.retired_import_receipts.json': {'version': 1, 'entries': {}},
}
FINALIZER_CLEAR = {'version': 1, 'active': None, 'completed': {}, 'finalized': {}}
CONFIRM = 'RESET FOR RETEST'


def _sha(path: Path) -> str:
    return sort.file_checksum(path).hex()


def _regular(path: Path, *, missing=False):
    if path.is_symlink() or (path.exists() and
        (not path.is_file() or path.stat().st_nlink != 1)):
        raise RuntimeError(f'Unsafe state or archive file: {path}')
    if not missing and not path.is_file():
        raise RuntimeError(f'Missing state or archive file: {path}')


def _directory(path: Path, *, missing=False):
    return sort._safe_directory(path, missing_ok=missing)


def _strict_empty(path: Path):
    if path.exists():
        _directory(path)
        if any(path.iterdir()):
            raise RuntimeError(f'Directory must be empty before reset: {path}')


def _safe_leaf(value):
    if (not sort._safe_name(value) or value.startswith('.') or
            any(ord(char) < 32 for char in value)):
        raise RuntimeError(f'Invalid original delivery name: {value!r}')
    return value


def _json(path: Path, default):
    _regular(path, missing=True)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


@contextmanager
def _engine_lock(*, artist_recovery=False):
    """Interoperate with MIXIE's existing process-wide, non-blocking lock."""
    lock = ROOT / '.mixie-ingest.lock'
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError('Unsafe ingestion lock.')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('MIXIE is already processing an operation.') from error
        from mixie import _require_installed
        _require_installed(ROOT)
        if not artist_recovery:
            from backups.artist_folders import require_ready
            require_ready()
        if os.path.lexists(layout.state(BACKUP) / layout.PENDING):
            raise RuntimeError('Archive migration must be recovered before retesting.')
        import mixie_legacy_snapshots as snapshots
        if snapshots.phase(BACKUP) in ('shelving','restoring'):
            raise RuntimeError('Resume loose backup relocation before retesting.')
        yield
    finally:
        os.close(descriptor)


def _source_inventory(source, ref, *, backup):
    """Verify immutable published archive and construct a copy-only restore plan."""
    descriptor = shared.validate_archive(backup, source, ref)
    _safe_leaf(source['source_name'])
    kind = source['source_kind']
    physical = source['source_hashes']
    expected = dict(physical)
    if kind == 'directory':
        if not expected or any(not isinstance(k, str) or not sort._is_sha256(v)
                               for k, v in expected.items()):
            raise RuntimeError('Invalid original directory manifest.')
        sort._validate_payload_manifest(expected, case_sensitive=source['provenance'].get('album_organization') is True)
        entries = {'files/' + name: digest for name, digest in expected.items()}
    elif kind in ('zip', 'file'):
        if set(expected) != {source['source_name']} or not sort._is_sha256(expected[source['source_name']]):
            raise RuntimeError('Invalid original container manifest.')
        entries = {'original.zip' if kind == 'zip' else 'original': expected[source['source_name']]}
    else:
        raise RuntimeError('Unknown archived original kind.')
    if descriptor['sha256'] != entries:
        raise RuntimeError('Published original inventory differs from its source receipt.')
    path = shared.archive_path(backup, source, ref)
    _regular(path)
    return {'name': source['source_name'], 'kind': kind,
            'hashes': expected, 'entries': entries, 'path': path,
            'archive_sha256': ref['file_sha256']}



def _preflight_storage(*, allow_existing_inbox=False):
    """Protect all known state before considering a library-derived test run."""
    if os.path.lexists(MARKER):
        raise RuntimeError('An interrupted retest transaction exists; recover it before continuing.')
    _directory(ROOT)
    backup = _directory(BACKUP)
    inbox = _directory(Path(sort.inbox_folder))
    library = _directory(Path(sort.music_library_folder))
    staging = _directory(Path(sort.staging_folder), missing=True)
    if library == inbox or any(library.is_relative_to(x) for x in (inbox, backup, staging)):
        raise RuntimeError('Configured library and storage boundaries overlap.')
    if library.stat().st_dev != backup.stat().st_dev:
        raise RuntimeError('Library and backups must share a filesystem for atomic recovery.')
    if not allow_existing_inbox:
        _strict_empty(inbox)
    else:
        # Existing originals may be in Inbox; hash without following links.
        if not sort.file_manifest(inbox):
            raise RuntimeError('Inbox is empty. Add original downloads before this retest mode.')
    if staging.exists():
        _strict_empty(staging)
    if sort.original_store().exists():
        _strict_empty(sort.original_store())
    provenance_root = sort.staging_db.root(base=ROOT)
    if provenance_root.exists():
        _directory(provenance_root)
    quarantine = layout.ops(BACKUP, finalizer.QUARANTINE_NAME)
    if quarantine.exists():
        _strict_empty(quarantine)
    state = finalizer._state()
    if state['active'] is not None or state['completed']:
        raise RuntimeError('An active or incomplete finalization must be recovered before retest.')
    issues = _json(ROOT / '.needs_review.json', {'version': 1, 'issues': []})
    if not isinstance(issues, dict) or issues.get('version') != 1 or issues.get('issues') != []:
        raise RuntimeError('Resolve pending or malformed review queue before retest.')
    return backup, inbox, library


def _library_snapshot_path(lib_files):
    """Store the full-library recovery image in the existing Library backup area."""
    digest = hashlib.sha256(json.dumps(lib_files, sort_keys=True).encode('utf-8')).hexdigest()[:20]
    folder = layout.ops(BACKUP, 'library-snapshots') if layout.active(BACKUP) else BACKUP / 'Library'
    return folder / f'FullLibrary-{digest}.zip'


def _verify_snapshot(path, expected):
    if not path.exists():
        return False
    _regular(path)
    if sort.zip_manifest(path) != expected:
        raise RuntimeError(f'Existing full-library snapshot does not match: {path}')
    return True


def _publish_library_snapshot(plan):
    """Create an immutable whole-library ZIP, publish only after byte verification."""
    destination = _library_snapshot_path(plan['library_hashes'])
    folder = _directory(destination.parent, missing=True)
    if not folder.exists():
        folder.mkdir(mode=0o700)
        sort._sync_directory(folder.parent)
    if _verify_snapshot(destination, plan['library_hashes']):
        return destination
    descriptor, tmp = tempfile.mkstemp(prefix='.mixie-full-library-', suffix='.partial', dir=folder)
    os.close(descriptor)
    temporary = Path(tmp)
    try:
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_STORED,
                             allowZip64=True) as saved:
            import mixie_progress as progress
            size = plan.get('size',0)
            with progress.phase('Writing recovery ZIP',len(plan['library_hashes']),size) as meter:
                for relative in sorted(plan['library_hashes']):
                    progress.write_member(saved,plan['library']/relative,relative,meter)
        if sort.zip_manifest(temporary) != plan['library_hashes']:
            raise RuntimeError('Full-library ZIP failed independent checksum verification.')
        if sort.file_manifest(plan['library']) != plan['library_hashes']:
            raise RuntimeError('Library changed during backup creation.')
        with temporary.open('rb') as completed:
            os.fsync(completed.fileno())
        try:
            os.link(temporary, destination)  # Exclusive, no replacement of an existing recovery ZIP.
        except FileExistsError:
            pass  # Verify the preexisting file after removing our temporary hardlink.
        temporary.unlink()
        sort._sync_directory(folder)
        if not _verify_snapshot(destination, plan['library_hashes']):
            raise RuntimeError('Full-library snapshot publication failed.')
        return destination
    finally:
        temporary.unlink(missing_ok=True)


def preflight_library(*, verbose=False, use_existing_inbox=False):
    """Verify a library-derived retest, independent of original download receipts.

    Inputs are COPIES of the currently tagged library, not the source downloads.
    This mode measures ingest/GUI behavior, not tagless-source identification.
    """
    backup, inbox, library = _preflight_storage(allow_existing_inbox=use_existing_inbox)
    lib_files = sort.file_manifest(library)
    if not lib_files:
        raise RuntimeError('Music Library is empty; nothing to retest.')
    sort._validate_payload_manifest(lib_files)
    albums = {}
    for relative, digest in lib_files.items():
        parts = relative.split('/')
        if len(parts) < 3 or any(not _safe_leaf(part) for part in parts[:2]):
            raise RuntimeError(f'Library file is outside Artist/Album layout: {relative}')
        key = tuple(parts[:2])
        album_relative = '/'.join(parts[2:])
        albums.setdefault(key, {})[album_relative] = digest
    if not albums:
        raise RuntimeError('No Artist/Album folders found in Music Library.')
    originals = {}
    if use_existing_inbox:
        inbox_hashes = sort.file_manifest(inbox)
    else:
        inbox_hashes = {}
    for (artist, album), hashes in sorted(albums.items()):
        label = sort.safe_path_part(artist + ' - ' + album)[:150]
        identity = hashlib.sha256((artist + '\0' + album).encode('utf-8')).hexdigest()[:12]
        name = f'{label}--retest-{identity}'
        _safe_leaf(name)
        sort._validate_payload_manifest(hashes)
        if not use_existing_inbox:
            originals[name] = {'name': name, 'kind': 'library_copy', 'hashes': hashes,
                               'path': library / artist / album}
    if len({name.casefold() for name in originals}) != len(originals):
        raise RuntimeError('Library album labels collide in Inbox; refusing retest.')
    library_bytes = sum((library / name).stat().st_size for name in lib_files)
    destination = _library_snapshot_path(lib_files)
    _directory(destination.parent, missing=True)
    already_saved = _verify_snapshot(destination, lib_files)
    backup_bytes = 0 if already_saved else library_bytes
    reserve = 256 * 1024 * 1024
    free_backup = shutil.disk_usage(backup).free
    free_inbox = shutil.disk_usage(inbox).free
    if backup.stat().st_dev == inbox.stat().st_dev:
        if free_backup < (0 if use_existing_inbox else library_bytes) + backup_bytes + reserve:
            raise RuntimeError('Not enough free space for verified backup and Inbox test copies.')
    elif free_backup < backup_bytes + reserve or (not use_existing_inbox and free_inbox < library_bytes + reserve):
        raise RuntimeError('Not enough free space for verified backup and Inbox test copies.')
    plan = {'mode': 'existing_inbox' if use_existing_inbox else 'library_copy',
            'inbox_hashes': inbox_hashes, 'library': library, 'inbox': inbox,
            'library_hashes': lib_files, 'originals': originals,
            'library_bytes': library_bytes,
            'download_bytes': 0 if use_existing_inbox else library_bytes,
            'archive_path': destination, 'albums': len(albums),
            'snapshots_exist': already_saved}
    if verbose:
        print('LIBRARY RETEST // READY')
        print('  Source: existing Inbox originals' if use_existing_inbox
              else '  Source: copies of tagged Music Library albums (NOT original downloads)')
        print(f'  Album folders: {len(albums)}; verified library files: {len(lib_files)}')
        if use_existing_inbox:
            print(f'  Existing Inbox files verified: {len(inbox_hashes)} (will be preserved)')
        else:
            print(f'  Library and Inbox test copy size: {library_bytes / 1024**3:.2f} GiB each')
        print(f'  Full recovery ZIP: {destination}')
        print(f'  Full recovery ZIP already exists: {already_saved}')
        print('  Existing library and import history will be retained in a dated recovery session.')
        print('  PREVIEW ONLY: no files changed.')
    return plan

def preflight(*, verbose=False):
    """Read-only, exhaustive preflight. Does not create snapshots or touch Inbox."""
    if os.path.lexists(MARKER):
        raise RuntimeError('An interrupted retest transaction exists; recover it before continuing.')
    _directory(ROOT)
    backup = _directory(BACKUP)
    inbox = _directory(Path(sort.inbox_folder))
    library = _directory(Path(sort.music_library_folder))
    staging = _directory(Path(sort.staging_folder), missing=True)
    if library == inbox or any(library.is_relative_to(x) for x in (inbox, backup, staging)):
        raise RuntimeError('Configured library and storage boundaries overlap.')
    if library.stat().st_dev != backup.stat().st_dev:
        raise RuntimeError('Library and backups must be on the same filesystem for atomic, recoverable relocation.')
    _strict_empty(inbox)
    if staging.exists():
        _strict_empty(staging)
    if sort.original_store().exists():
        _strict_empty(sort.original_store())
    provenance_root = sort.staging_db.root(base=ROOT)
    if provenance_root.exists():
        _directory(provenance_root)
    quarantine = layout.ops(BACKUP, finalizer.QUARANTINE_NAME)
    if quarantine.exists():
        _strict_empty(quarantine)
    state = finalizer._state()
    if state['active'] is not None or state['completed']:
        raise RuntimeError('Finalization has an active or incomplete transaction; finish recovery first.')
    if not state['finalized']:
        raise RuntimeError('No finalized library receipts were found. Refusing to clear a library with unknown original coverage.')
    issues = _json(ROOT / '.needs_review.json', {'version': 1, 'issues': []})
    if not isinstance(issues, dict) or issues.get('version') != 1 or issues.get('issues') != []:
        raise RuntimeError('Pending or malformed review queue; resolve it before retesting.')
    lib_files = sort.file_manifest(library)
    if not lib_files:
        raise RuntimeError('Library is empty; nothing needs resetting.')
    covered = {}
    originals = {}
    for fingerprint, row in state['finalized'].items():
        if not sort._is_sha256(fingerprint) or row.get('fingerprint') != fingerprint:
            raise RuntimeError('Invalid finalized album fingerprint.')
        if not isinstance(row.get('originals'), dict) or row['originals'].get('format') != 'shared_originals_v1':
            raise RuntimeError('Legacy Originals archive encountered. This safe reset supports verified shared-original deliveries only.')
        finalizer._validate_archives(row)
        album_root = Path(row['library_root'])
        if not album_root.is_relative_to(library):
            raise RuntimeError('Album receipt references another library.')
        for relative, digest in row['library_hashes'].items():
            path = (album_root / relative)
            if not path.is_relative_to(library):
                raise RuntimeError('Invalid finalized library member.')
            leaf = path.relative_to(library).as_posix()
            if leaf in covered and covered[leaf] != digest:
                raise RuntimeError('Conflicting library archive owners.')
            covered[leaf] = digest
        for source in row['sources']:
            reference = row['originals']['deliveries'].get(source['name'])
            if not isinstance(reference, dict) or not isinstance(reference.get('archive'), dict):
                raise RuntimeError('Missing source archive pin.')
            recovered = _source_inventory(source, reference['archive'], backup=backup)
            name = recovered['name']
            if name in originals:
                prior = originals[name]
                if (prior['kind'], prior['hashes']) != (recovered['kind'], recovered['hashes']):
                    raise RuntimeError('Two original deliveries use the same name but different bytes; cannot restore safely.')
            else:
                originals[name] = recovered
    if covered != lib_files:
        extra = len(set(lib_files) - set(covered))
        missing = len(set(covered) - set(lib_files))
        raise RuntimeError(f'Library does not exactly match finalized archived albums (unmanaged={extra}, missing={missing}); reset refused.')
    if not originals:
        raise RuntimeError('No independently verified original downloads found.')
    # Validate no name can conflict with another restore root or hidden state.
    if len({name.casefold() for name in originals}) != len(originals):
        raise RuntimeError('Original download names collide when case-folded.')
    library_bytes = sum((library / name).stat().st_size for name in lib_files)
    input_bytes = 0
    for entry in originals.values():
        with zipfile.ZipFile(entry['path']) as zipped:
            input_bytes += sum(zipped.getinfo(name).file_size for name in entry['entries'])
    archive_path = (layout.state(BACKUP)/'library-snapshots' if layout.active(BACKUP) else BACKUP) / ('MusicLibrary-' + hashlib.sha256(json.dumps(lib_files, sort_keys=True).encode()).hexdigest()[:16] + '.zip')
    if archive_path.exists():
        _regular(archive_path)
        if sort.zip_manifest(archive_path) != lib_files:
            raise RuntimeError('Existing full-library snapshot is corrupt.')
        backup_bytes = 0
    else:
        backup_bytes = library_bytes
    inbox_bytes = input_bytes
    reserve = 256 * 1024 * 1024
    free = shutil.disk_usage(backup).free
    inbox_free = shutil.disk_usage(inbox).free
    if backup.stat().st_dev == inbox.stat().st_dev:
        if free < backup_bytes + inbox_bytes + reserve:
            raise RuntimeError('Insufficient space for both the full-library ZIP and restored downloads.')
    elif free < backup_bytes + reserve or inbox_free < inbox_bytes + reserve:
        raise RuntimeError('Insufficient free space on backup or Inbox filesystem.')
    report = {'library': library, 'inbox': inbox, 'library_hashes': lib_files,
              'originals': originals, 'library_bytes': library_bytes,
              'download_bytes': input_bytes, 'archive_path': archive_path,
              'free_bytes': free, 'snapshots_exist': archive_path.exists(),
              'albums': len(state['finalized'])}
    if verbose:
        print(f'LIBRARY RETEST // READY\n  Finalized albums: {report["albums"]}\n  Library files: {len(lib_files)}')
        print(f'  Original deliveries: {len(originals)}')
        print(f'  Library size: {library_bytes / 1024**3:.2f} GiB')
        print(f'  Downloads to restore: {input_bytes / 1024**3:.2f} GiB')
        print(f'  Backup: {archive_path}')
        print(f'  Current free space: {free / 1024**3:.2f} GiB')
        print('  NO FILES CHANGED. Preparation requires typing RESET FOR RETEST.')
    return report


def _restore_source(item, destination):
    """Stream only pinned archive members into a new, private restore directory."""
    if os.path.lexists(destination):
        raise RuntimeError('Restore destination collision.')
    if item['kind'] in ('directory', 'library_copy'):
        destination.mkdir(mode=0o700)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
    if item['kind'] == 'library_copy':
        source = _directory(item['path'])
        if sort.file_manifest(source) != item['hashes']:
            raise RuntimeError('Library album changed before it could be copied for retesting.')
        for relative, digest in sorted(item['hashes'].items()):
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            original = source / relative
            if original.is_symlink() or not original.is_file():
                raise RuntimeError('Library source became unsafe during retest.')
            with original.open('rb') as input_file, target.open('xb') as output_file:
                shutil.copyfileobj(input_file, output_file, 1024 * 1024)
                output_file.flush()
                os.fsync(output_file.fileno())
            if _sha(target) != digest:
                raise RuntimeError('Library test copy changed during restoration.')
        if sort.file_manifest(source) != item['hashes'] or sort.file_manifest(destination) != item['hashes']:
            raise RuntimeError('Library retest copy failed final verification.')
        return
    with zipfile.ZipFile(item['path']) as zipped:
        if item['kind'] == 'directory':
            for relative, digest in sorted(item['hashes'].items()):
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with zipped.open('files/' + relative) as src, target.open('xb') as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
                if _sha(target) != digest:
                    raise RuntimeError('Restored original directory file failed checksum.')
        else:
            key = 'original.zip' if item['kind'] == 'zip' else 'original'
            with zipped.open(key) as src, destination.open('xb') as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            if _sha(destination) != item['hashes'][item['name']]:
                raise RuntimeError('Restored original container failed checksum.')
    if item['kind'] == 'directory' and sort.file_manifest(destination) != item['hashes']:
        raise RuntimeError('Restored original directory differs from archive.')


def _safe_copy_state(session):
    state_dir = session / 'state'
    state_dir.mkdir()
    sources = [(ROOT / name, state_dir / name) for name in STATE_NAMES]
    sources.append((layout.ledger(BACKUP), state_dir / finalizer.LEDGER_NAME))
    pins = {}
    for src, dst in sources:
        _regular(src, missing=True)
        if src.exists():
            with src.open('rb') as input_file, dst.open('xb') as output:
                shutil.copyfileobj(input_file, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            if _sha(src) != _sha(dst):
                raise RuntimeError('State history backup checksum mismatch.')
            pins[src.name] = _sha(dst)
        else:
            pins[src.name] = None
    sort._sync_directory(state_dir)
    return pins


def _update_marker(record):
    sort._atomic_json(MARKER, record)


def prepare(confirmation, *, mode="library"):
    if confirmation != CONFIRM or mode != "library":
        raise RuntimeError('Use the confirmed full-library retest. Original restoration is retired.')
    import mixie_full_retest
    return mixie_full_retest.prepare()


def _legacy_prepare(confirmation, *, mode="originals"):
    """Historical transaction used to reproduce pre-upgrade interruptions."""
    if confirmation != CONFIRM:
        raise RuntimeError('Retest requires exact explicit confirmation.')
    with _engine_lock(), sort._staging_lock():
        if mode not in ('originals', 'library_copy', 'existing_inbox'):
            raise RuntimeError('Unknown retest input mode.')
        plan = (preflight(verbose=True) if mode == 'originals' else
                preflight_library(verbose=True, use_existing_inbox=(mode == 'existing_inbox')))
        print('Creating or verifying complete Music Library ZIP...')
        backup_zip = (archive.create_verified_zip(plan['library'], 'MusicLibrary') if mode == 'originals'
                      else _publish_library_snapshot(plan))
        if sort.zip_manifest(backup_zip) != plan['library_hashes']:
            raise RuntimeError('Full library backup failed independent verification.')
        if sort.file_manifest(plan['library']) != plan['library_hashes']:
            raise RuntimeError('Library changed during snapshot publication.')
        _directory(SESSIONS, missing=True)
        SESSIONS.mkdir(exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime())
        session = SESSIONS / f'{stamp}-{secrets.token_hex(5)}'
        session.mkdir(mode=0o700)
        sort._sync_directory(SESSIONS)
        print(f'Preserving previous state in: {session}')
        state_hashes = _safe_copy_state(session)
        journal = {
            'version': 1, 'session': str(session), 'library': str(plan['library']),
            'inbox': str(plan['inbox']), 'backup_zip': str(backup_zip),
            'library_hashes': plan['library_hashes'], 'state_hashes': state_hashes,
            'mode': mode, 'inbox_hashes': plan.get('inbox_hashes', {}),
            'restored': {name: {'kind': 'directory' if row['kind'] == 'library_copy' else row['kind'], 'hashes': row['hashes']}
                         for name, row in plan['originals'].items()},
            'phase': 'restoring_sources',
        }
        _update_marker(journal)  # Blocks all ingest until we finish or recover.
        temporary = plan['inbox'] / ('.mixie-retest-restore-' + session.name)
        try:
            if mode != 'existing_inbox':
                temporary.mkdir(mode=0o700)
            for name, item in sorted(plan['originals'].items()):
                _restore_source(item, temporary / name)
            for name, item in sorted(plan['originals'].items()):
                candidate = temporary / name
                target = plan['inbox'] / name
                if os.path.lexists(target):
                    raise RuntimeError(f'Inbox conflict arose during restore: {name}')
                candidate.rename(target)
                if item['kind'] in ('directory', 'library_copy'):
                    if sort.file_manifest(target) != item['hashes']:
                        raise RuntimeError('Restored download changed after Inbox publication.')
                elif _sha(target) != item['hashes'][name]:
                    raise RuntimeError('Restored download changed after Inbox publication.')
                print(f'Published {"library test copy" if mode == "library_copy" else "original download"}: {name}')
            if mode != 'existing_inbox':
                temporary.rmdir()
            sort._sync_directory(plan['inbox'])
            if mode == 'existing_inbox' and sort.file_manifest(plan['inbox']) != plan['inbox_hashes']:
                raise RuntimeError('Inbox original downloads changed during retest preparation.')
            journal['phase'] = 'sources_restored'
            _update_marker(journal)
            if sort.file_manifest(plan['library']) != plan['library_hashes']:
                raise RuntimeError('Library changed during original restoration.')
            previous = session / 'previous_library'
            if os.path.lexists(previous):
                raise RuntimeError('Previous library quarantine already exists.')
            plan['library'].rename(previous)  # Same-filesystem, atomic rename.
            sort._sync_directory(plan['library'].parent)
            journal['phase'] = 'library_parked'
            _update_marker(journal)
            plan['library'].mkdir(mode=0o700)
            if sort.file_manifest(previous) != plan['library_hashes']:
                raise RuntimeError('Quarantined library failed byte verification.')
            print('Previous Music Library parked intact and reverified.')
            provenance_root = sort.staging_db.root(base=ROOT)
            if provenance_root.exists():
                _directory(provenance_root)
                parked_provenance = session / 'previous_provenance'
                if os.path.lexists(parked_provenance):
                    raise RuntimeError('Provenance history destination already exists.')
                provenance_root.rename(parked_provenance)
                provenance_root.mkdir(mode=0o700)
                sort._sync_directory(ROOT)
                journal['provenance_parked'] = True
                _update_marker(journal)
            journal['phase'] = 'clearing_receipts'
            _update_marker(journal)
            for name, record in RESET_VALUES.items():
                sort._atomic_json(ROOT / name, record)
            sort._atomic_json(layout.ledger(BACKUP), FINALIZER_CLEAR)
            if mode == 'existing_inbox' and sort.file_manifest(plan['inbox']) != plan['inbox_hashes']:
                raise RuntimeError('Existing Inbox originals changed during retest reset.')
            if sort.file_manifest(plan['library']) or sort.file_manifest(previous) != plan['library_hashes']:
                raise RuntimeError('Retest library did not reset cleanly.')
            journal['phase'] = 'ready'
            sort._atomic_json(session / 'session.json', journal)
            MARKER.unlink()
            sort._sync_directory(ROOT)
            print('RETEST READY // Previous library, test inputs and history are protected.')
            if mode == 'existing_inbox':
                print(f'  Existing original downloads preserved in: {plan["inbox"]}')
            else:
                print(f'  {"Tagged library copies" if mode == "library_copy" else "Original downloads"} restored to: {plan["inbox"]}')
            print(f'  Empty Music Library ready at: {plan["library"]}')
            print(f'  Previous library + receipt history: {session}')
            print(f'  Verified full-library ZIP: {backup_zip}')
            print('  Auto-Ingest may now be run in the GUI.')
            return session
        except BaseException:
            print('RETEST INTERRUPTED // Do not ingest. Restore the transaction before proceeding.')
            print('  Recovery marker: ' + str(MARKER))
            print('  Current originals, previous library, and state backups are intentionally retained.')
            raise


def undo_interrupted(confirmation):
    """Restore pre-retest state after a crash; quarantine newly restored Inbox data."""
    if confirmation != 'UNDO INTERRUPTED RETEST':
        raise RuntimeError('Recovery requires exact confirmation.')
    with _engine_lock():
        _regular(MARKER)
        record = json.loads(MARKER.read_text(encoding='utf-8'))
        if record.get('version') != 1:
            raise RuntimeError('Invalid recovery marker.')
        session = Path(record.get('session', ''))
        if (not session.is_absolute() or session.parent != SESSIONS or
                session.is_symlink() or not session.is_dir()):
            raise RuntimeError('Invalid recovery directory; manual restoration required.')
        library, inbox = Path(record['library']), Path(record['inbox'])
        if library != Path(sort.music_library_folder) or inbox != Path(sort.inbox_folder):
            raise RuntimeError('Configured directories changed; restore original settings first.')
        hashes = record['library_hashes']
        if not isinstance(hashes, dict) or not hashes:
            raise RuntimeError('Recovery library manifest is invalid.')
        previous = session / 'previous_library'
        if previous.exists():
            if sort.file_manifest(previous) != hashes:
                raise RuntimeError('Previous library bytes changed; recovery blocked.')
            if library.exists():
                if sort.file_manifest(library):
                    raise RuntimeError('Current library contains new files; cannot automatically undo.')
                library.rmdir()
            previous.rename(library)
            sort._sync_directory(library.parent)
        elif sort.file_manifest(library) != hashes:
            raise RuntimeError('Neither active nor parked library matches the recovery receipt.')
        parked_provenance = session / 'previous_provenance'
        provenance_root = sort.staging_db.root(base=ROOT)
        if parked_provenance.exists():
            _directory(parked_provenance)
            if provenance_root.exists():
                _directory(provenance_root)
                # Ignore only the lock created by the staging reset; everything
                # else is evidence of a new import and must not be discarded.
                if any(item.name != '.lock' for item in provenance_root.iterdir()):
                    raise RuntimeError('New staging provenance appeared; manual recovery required.')
                recovered_provenance = session / 'recovered_provenance'
                if os.path.lexists(recovered_provenance):
                    raise RuntimeError('Recovery provenance destination collision.')
                provenance_root.rename(recovered_provenance)
            parked_provenance.rename(provenance_root)
        # No destructive cleanup of originals: move restored deliveries to session.
        recovered = session / 'recovered_inbox'
        recovered.mkdir(exist_ok=True)
        for name, item in sorted(record['restored'].items()):
            _safe_leaf(name)
            source = inbox / name
            if not source.exists():
                continue
            if source.is_symlink():
                raise RuntimeError('Original source became a symlink; recovery blocked.')
            expected = item['hashes']
            actual = sort.file_manifest(source) if item['kind'] == 'directory' else {name: _sha(source)}
            if actual != expected:
                raise RuntimeError('Restored original changed; recovery blocked.')
            if os.path.lexists(recovered / name):
                raise RuntimeError('Recovered original destination already exists.')
            source.rename(recovered / name)
        for candidate in inbox.glob('.mixie-retest-restore-*'):
            if candidate.is_symlink() or not candidate.is_dir() or candidate.name != '.mixie-retest-restore-' + session.name:
                raise RuntimeError('Unexpected temporary restore directory.')
            destination = recovered / candidate.name
            if os.path.lexists(destination):
                raise RuntimeError('Temporary recovery destination already exists.')
            candidate.rename(destination)
        pins = record['state_hashes']
        for name in (*STATE_NAMES, finalizer.LEDGER_NAME):
            source = session / 'state' / name
            destination = layout.ledger(BACKUP) if name == finalizer.LEDGER_NAME else ROOT / name
            _regular(destination, missing=True)
            expected = pins.get(name)
            if expected is None:
                # Only our known reset values may be retired automatically.
                current = _json(destination, None)
                if current not in (None, FINALIZER_CLEAR if name == finalizer.LEDGER_NAME else RESET_VALUES[name]):
                    raise RuntimeError('New state appeared after reset; manual recovery required.')
                if destination.exists():
                    destination.unlink()
                continue
            _regular(source)
            if _sha(source) != expected:
                raise RuntimeError('Historical receipt backup checksum failed.')
            temp = destination.with_name(destination.name + '.retest-restore-' + session.name)
            if os.path.lexists(temp):
                raise RuntimeError('State recovery temporary already exists.')
            with source.open('rb') as src, temp.open('xb') as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            if _sha(temp) != expected:
                raise RuntimeError('State recovery write verification failed.')
            os.replace(temp, destination)
            sort._sync_directory(destination.parent)
        sort._atomic_json(session / 'recovery.json', {'version': 1, 'status': 'restored', 'session': str(session)})
        MARKER.unlink()
        sort._sync_directory(ROOT)
        print('RECOVERY COMPLETE // Previous library and state restored.')
        print(f'Any restored downloads were preserved under: {recovered}')
        return session


def cli(args):
    import mixie_full_retest as full
    import mixie_progress as progress
    repair = args[:1] == ['--artist-folders']
    alias = (args[:1] == ['--artist-alias'] and len(args) >= 3
             and args[3:] in ([], ['--apply'], ['--merge'], ['--merge', '--apply']))
    merge = alias and args[3:4] == ['--merge']
    if repair or alias:
        from backups import artist_folders
        from ingest.artist_folders import link
        apply = args[-1] == '--apply' if repair else args[3:] in (['--apply'], ['--merge', '--apply'])
        options = args[1:-1] if apply else args[1:]
        if repair and options and (options[0] != '--group' or len(options) < 2):
            raise ValueError('Use --artist-folders [--group "Artist" ...] [--apply].')
        group = options[1:] if repair else []
        with _engine_lock(artist_recovery=repair or merge), progress.task('Artist folders', 'Music Library'):
            if os.path.lexists(MARKER) or finalizer._state()['active'] is not None:
                raise RuntimeError('Finish retest recovery and pending finalization before changing artist folders.')
            if repair:
                artist_folders.repair(apply=apply, group=group)
            elif merge:
                artist_folders.repair(apply=apply, alias=(args[1], args[2]))
            else:
                link(args[1], args[2], apply=apply)
            if not apply:
                print('Preview only. Add --apply to save these changes.')
        return 0
    if args[:1] == ['--library-copies'] and len(args) >= 2 and args[2:] in ([], ['--apply']):
        from ingest import library_copies
        parts = args[1].split('/')
        if len(parts) != 2 or not all(sort._safe_name(n) for n in parts):
            raise ValueError('Use a relative Artist/Album folder from Music Library.')
        with _engine_lock(), progress.task(parts[1], 'Library copies'):
            if os.path.lexists(MARKER):
                raise RuntimeError('Finish retest recovery before checking copies.')
            album = sort._safe_directory(Path(sort.music_library_folder).joinpath(*parts))
            count = library_copies.reconcile({album}, apply=bool(args[2:]))
            if not count:
                print('No additional library files matched a verified duplicate receipt in this album.')
            elif not args[2:]:
                print('Preview only. Use --apply to consolidate verified copies and retain the previous ZIP.')
        return 0
    if args == ['--check-library']:
        import mixie_retest_report as report
        print(report.check_text(report.quick_check()))
        return 0
    if args == ['--preview-full-library']:
        with _engine_lock(), progress.task('Music Library retest','Full Music Library'):
            full.preview_full()
        return 0
    if args == ['--prepare-full-library',CONFIRM]:
        full.prepare()
        return 0
    if args == ['--restore-full-library','RESTORE PREVIOUS LIBRARY']:
        full.restore()
        return 0
    if args == ['--retest-results']:
        import mixie, mixie_retest_report
        with _engine_lock():
            mixie_retest_report.display(mixie_retest_report.report(mixie))
        return 0
    if args == ['--undo-interrupted','UNDO INTERRUPTED RETEST'] and (_json(MARKER,{}) or {}).get('full_retest'):
        full.restore()
        return 0
    if args == ['--undo-interrupted', 'UNDO INTERRUPTED RETEST']:
        undo_interrupted('UNDO INTERRUPTED RETEST')
        return 0
    print('Use --check-library, --artist-folders [--group "Artist" ...] [--apply], --artist-alias "Credit" "Folder" [--merge] [--apply], '
          '--library-copies "Artist/Album" [--apply], --preview-full-library, '
          '--prepare-full-library "RESET FOR RETEST" or --retest-results.')
    print('Legacy recovery remains available with --restore-full-library "RESTORE PREVIOUS LIBRARY".')
    return 2


if __name__ == '__main__':
    try:
        raise SystemExit(cli(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError, zipfile.BadZipFile) as error:
        print(f'RETEST BLOCKED: {error}', file=sys.stderr)
        raise SystemExit(1)
