"""Resolve historical count-labelled album paths after a verified same-parent directory rename."""
import ctypes
import hashlib
import json
import os
import re
from pathlib import Path

import sort
import tag

COUNTED = re.compile(r'(.+) \(Incomplete, ([0-9]+) of ([0-9]+|unknown)\)', re.I)


def _record(old):
    key = hashlib.sha256(old.relative_to(Path(sort.music_library_folder)).as_posix().encode()).hexdigest()
    return Path(tag.script_folder)/'.mixie_state'/'album-folders'/(key+'.json')


def _next_name(old, target):
    """A historical name can progress to a larger owned count or its unsuffixed parent."""
    first, next_count = COUNTED.fullmatch(old.name), COUNTED.fullmatch(target.name)
    return (first and old.parent == target.parent and (target.name == first[1] or
            next_count and next_count[1] == first[1] and int(next_count[2]) > int(first[2])
            and next_count[3].isdigit() and int(next_count[2]) < int(next_count[3])
            and first[3] in ('unknown', next_count[3])))


def live_path(path):
    """Follow recorded artist moves and increasing coverage of the same album."""
    path = Path(path)
    root = Path(sort.music_library_folder)
    if not path.is_relative_to(root) or '..' in path.parts:
        return path
    rel = path.relative_to(root)
    if len(rel.parts) < 2:
        return path
    from backups.artist_folders import live_folder
    current = root.joinpath(*rel.parts[:2])
    while COUNTED.fullmatch(current.name):
        record = _record(current)
        sort._safe_directory(record.parent, missing_ok=True)
        if not os.path.lexists(record):
            moved = live_folder(current)
            if moved == current:
                break
            current = moved
            continue
        if record.is_symlink() or not record.is_file() or record.stat().st_nlink != 1:
            raise ValueError('Unsafe partial-album folder record.')
        data = json.loads(record.read_bytes())
        target = root/str(data.get('new', ''))
        if (data.get('version') != 1 or data.get('old') != current.relative_to(root).as_posix()
                or not _next_name(current,target) or not data.get('files')):
            raise ValueError('Invalid partial-album folder record.')
        sort._safe_directory(current, missing_ok=True)
        sort._safe_directory(target, missing_ok=True)
        if current.exists():
            if target.exists() or _record(target).exists():
                raise ValueError('Both the historical partial and its successor exist.')
            break  # A sealed rename intent can safely be retried from the original directory.
        current = target
    return live_folder(current).joinpath(*rel.parts[2:])


def recovery_matches(folder, current, fingerprint):
    """A retry may see some or all copied outputs before the newer receipt was published."""
    records = Path(tag.script_folder)/'.mixie_state'/'album-folders'
    if not sort._is_sha256(fingerprint):
        return False
    index = sort._safe_directory(records/'by-delivery', missing_ok=True)/(fingerprint+'.json')
    if not os.path.lexists(index):
        return False
    if index.is_symlink() or not index.is_file() or index.stat().st_nlink != 1:
        raise ValueError('Unsafe album move recovery index.')
    key = json.loads(index.read_bytes())
    if not isinstance(key,str) or not sort._is_sha256(key):
        raise ValueError('Invalid album move recovery key.')
    path = records/(key+'.json')
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('The recorded album move is unavailable.')
    state = json.loads(path.read_bytes())
    root = Path(sort.music_library_folder)
    old = root/state['old']
    if (_record(old) != path or state.get('delivery') != fingerprint
            or root/state['new'] != folder or live_path(old) != folder):
        return False
    before, planned = state['files'], state.get('outputs') or {}
    sort._validate_payload_manifest(before)
    sort._validate_payload_manifest(planned)
    if any(current.get(n) != digest for n,digest in before.items()):
        raise ValueError('An existing file changed during interrupted album publication.')
    if any(planned.get(n) != digest for n,digest in current.items() if n not in before):
        raise ValueError('An unverified file appeared during interrupted album publication.')
    return True


def adopt(old, target, snapshot, *, fingerprint=None, outputs=None):
    """Durably bind the old location before an atomic, no-replace rename. Retry is safe at either boundary."""
    root = Path(sort.music_library_folder)
    match = COUNTED.fullmatch(old.name)
    if (not match or not _next_name(old,target) or not old.is_relative_to(root)
            or len(old.relative_to(root).parts) != 2 or not snapshot):
        raise ValueError('Invalid partial-album folder transition.')
    if live_path(old) == target:
        if sort.file_manifest(target) != snapshot:
            raise ValueError('The previously moved album changed.')
        return
    if os.path.lexists(target) or sort.file_manifest(old) != snapshot:
        raise ValueError('The album changed before its folder could be advanced.')
    record = _record(old)
    sort._safe_directory(record.parent, create=True)
    data = {'version':1, 'old':old.relative_to(root).as_posix(), 'new':target.relative_to(root).as_posix(),
            'files':snapshot}
    if fingerprint is not None:
        if not sort._is_sha256(fingerprint) or not outputs:
            raise ValueError('A source-bound output plan is required for album move recovery.')
        sort._validate_payload_manifest(outputs)
        data.update(delivery=fingerprint, outputs=outputs)
    if os.path.lexists(record):
        if json.loads(record.read_bytes()) != data:
            raise ValueError('An interrupted album move has a different inventory.')
    else:
        sort._atomic_json(record, data)
    if fingerprint is not None:
        directory = sort._safe_directory(record.parent/'by-delivery', create=True)
        index = directory/(fingerprint+'.json')
        if os.path.lexists(index):
            if index.is_symlink() or not index.is_file() or json.loads(index.read_bytes()) != record.stem:
                raise ValueError('Album move recovery index differs from the current delivery.')
        else:
            sort._atomic_json(index,record.stem)
    # SteamOS/Linux renameat2 refuses even a concurrently created empty destination.
    move = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if move is None:
        raise ValueError('This filesystem host does not support a no-replace album rename.')
    if move(-100, os.fsencode(old), -100, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))
    sort._sync_directory(target.parent)
    if sort.file_manifest(target) != snapshot:
        raise RuntimeError('Album inventory changed during the folder rename.')
