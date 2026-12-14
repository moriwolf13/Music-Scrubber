"""Reconcile missing albums only after an explicit, successful full backup.

A baseline describes albums seen on this exact filesystem. It never supplies
paths to delete. Candidates come from walking the managed ZIP folder again.
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import zipfile

import constants
import mixie_archive_layout as layout
import mixie_events
import mixie_finalizer as final
import backups.library as backup
import sort


def identity(folder):
    info = sort._safe_directory(folder).stat()
    return [str(folder), info.st_dev, info.st_ino]


def signature(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def album_id(files):
    return signature(sorted(digest for _, digest in files.values()))


def has_music(names):
    return any(Path(name).suffix.lower() in constants.music_file_types for name in names)


def _restore(library, source, inventory, stamp):
    parent = sort._safe_directory(library / source.parent.name, create=True)
    target = parent / source.stem
    expected = {k: v for k, v in inventory.items() if k != backup.MANIFEST}
    with tempfile.TemporaryDirectory(dir=parent, prefix='.mixie-restore-') as tmp:
        stage = Path(tmp) / 'album'
        with zipfile.ZipFile(source) as saved:
            size = sum(saved.getinfo(name).file_size for name in expected)
            backup.require_space(parent, size, len(expected))
            for name in expected:
                if not all(sort._safe_name(part) for part in name.split('/')):
                    raise ValueError('Unsafe member in album backup.')
                file = stage / name
                file.parent.mkdir(parents=True, exist_ok=True)
                with saved.open(name) as stream, file.open('xb') as output:
                    shutil.copyfileobj(stream, output, 1024**2)
                    output.flush()
                    os.fsync(output.fileno())
        if sort.file_manifest(stage) != expected or backup._stamp(source) != stamp:
            raise RuntimeError('Restore verification failed. ZIP retained.')
        layout.rename_noreplace(stage, target)
        sort._sync_directory(parent)


def _candidates(root, library, previous, live, state):
    pins = json.dumps(state, ensure_ascii=False)
    single_albums = {layout.read(p)['album'] for p in
                     layout._files(layout.state(root).parent / 'single-receipts') if p.suffix == '.json'}
    for path in sorted(layout._files(root / 'Library')):
        artist, album = path.parent.name, path.stem
        key = f'{artist}/{album}'
        if (len(path.relative_to(root / 'Library').parts) != 2 or path.suffix != '.zip'
                or key not in previous or key in live or artist == backup.EXTRAS
                or not all(sort._safe_name(part) for part in (artist, album))):
            continue
        if (str(library / key) in single_albums or os.path.lexists(library / key)
                or json.dumps(str(path), ensure_ascii=False) in pins):
            print(f'Kept {key} · existing folder or receipt dependency')
            continue
        sort._safe_directory(library / artist, missing_ok=True)
        inventory, _, stamp = backup.inspect_zip(path)
        if previous[key]['manifest'] != inventory[backup.MANIFEST]:
            print(f'Kept {key} · backup changed independently')
            continue
        yield key, (path, inventory, stamp)


def reconcile(hashes, policy, *, decision=None, token=None):
    """Called under the ingest lock. Retests and partial ingests bypass this."""
    root = final._root()
    library = sort._safe_directory(sort.music_library_folder)
    record = layout.directory(layout.state(root).parent, create=True) / 'album-index.json'
    before = layout.read(record) if os.path.lexists(record) else {}
    location = identity(library)
    previous = before.get('albums', {}) if before.get('location') == location else {}
    live = {}
    for (artist, album), files in backup.groups(library, hashes).items():
        if artist == backup.EXTRAS or not has_music(files):
            continue
        path = root / 'Library' / artist / (album + '.zip')
        with zipfile.ZipFile(path) as saved:
            manifest = hashlib.sha256(saved.read(backup.MANIFEST)).hexdigest()
        live[f'{artist}/{album}'] = dict(manifest=manifest, content=album_id(files),
                                       parent=identity(library / artist))
    if not live:
        if decision:
            raise RuntimeError('No complete music albums. All prior backups kept.')
        print('No album folders with music. All prior backups kept.')
        return
    state = final._state()
    if state['active'] or os.path.lexists(layout.state(root) / layout.PENDING):
        raise RuntimeError('Finish pending work before reconciling backups.')
    missing = dict(_candidates(root, library, previous, live, state))
    current = {**previous, **live}
    # Only a one-to-one move of all file bytes qualifies as a rename.
    old_counts = Counter(item['content'] for item in previous.values())
    added = Counter(item['content'] for key, item in live.items() if key not in previous)
    renamed = {key for key in missing if not previous[key].get('keep')
               and old_counts[previous[key]['content']] == 1
               and added[previous[key]['content']] == 1}
    pending = [key for key in missing if key not in renamed and not previous[key].get('keep')]
    preview = signature([location, hashes, pending, {key: missing[key][2] for key in pending}])[:20]
    if decision and (decision not in ('retain', 'restore', 'remove') or token != preview or not pending):
        raise RuntimeError('Backup choices changed. Run Backup Library again.')
    if policy == 'Remove' and pending and not decision:
        # A missing artist directory or a sudden drop could mean an unmounted
        # subtree. Keep the files and ask even with automatic removal enabled.
        stable = all((library / key).parent.is_dir() and
                     previous[key]['parent'] == identity((library / key).parent) for key in pending)
        if stable and len(pending) * 4 <= len(previous) and previous.keys() & live.keys():
            decision = 'remove'
        else:
            print('Unusually large change or missing artist folder. Automatic removal paused.')
    if pending and not decision:
        print('Albums missing from the current library. Backups kept:')
        for key in pending:
            print(f'  {key}')
        if policy != 'Retain':
            print(f'Choose restore, retain or remove with --resolve-backups {preview} ACTION')
            mixie_events.emit('backup_choices', choices=pending, token=preview)
    if renamed or decision:
        if sort.file_manifest(library) != hashes or identity(library) != location or state != final._state():
            raise RuntimeError('Library changed before backup decisions. Retry the backup.')
        for key in sorted(renamed | (set(pending) if decision else set())):
            path, inventory, stamp = missing[key]
            if (backup._stamp(path) != stamp or os.path.lexists(library / key)
                    or identity(library) != location):
                raise RuntimeError(f'Album changed during backup decisions: {key}')
            if key in renamed or decision == 'remove':
                path.unlink()
                sort._sync_directory(path.parent)
                current.pop(key)
                print(f'Removed previous ZIP for {key}')
            elif decision == 'restore':
                _restore(library, path, inventory, stamp)
                print(f'Restored {key}')
            else:
                current[key] = dict(previous[key], keep=True)
    sort._atomic_json(record, dict(location=location, albums=current))


def resolve(token, decision):
    from backups.retirement import _readback
    root = final._root()
    library = sort._safe_directory(sort.music_library_folder)
    reconcile(_readback(root, library), 'Ask', decision=decision, token=token)
