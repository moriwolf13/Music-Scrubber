"""Offline, resumable artist-folder repair. The caller holds the engine lock."""
from functools import lru_cache
from pathlib import Path
import os

import constants
import mixie_archive_layout as layout
from backups import library as backup, singles
from ingest import artist_folders as folders
from ingest.artist_folders import COMPILATION, _links_path, _valid
from mixie_versions import compilation_credit, credit_key, preferred_credit
import sort


def _target(name):
    return sort.safe_path_part(preferred_credit(name))


def _credit_move(old, new):
    """Check a saved move using its names, independent of later preferences."""
    return (compilation_credit(new) != COMPILATION and folders.credit_owner(old, [new]) == new
            and folders.credit_owner(new) == new)


def _directory(root):
    return _links_path(root).with_suffix('')


def _record(root, old):
    import hashlib
    return _directory(root) / (hashlib.sha256(os.fsencode(old)).hexdigest() + '.json')


def records():
    root = Path(sort.music_library_folder)
    directory = sort._safe_directory(_directory(root), missing_ok=True)
    if directory.exists():
        for path in sorted(directory.glob('*.json')):
            yield _read(path, backup._stamp(path), root)


def require_ready():
    for data in records():
        if data['done']:
            continue
        if 'alias' in data:
            import shlex
            args = shlex.join(['--artist-alias', data['old'], data['new'], '--merge', '--apply'])
            raise RuntimeError(f'Resume the interrupted artist alias merge with {args}.')
        raise RuntimeError('Resume the interrupted artist folder repair with --artist-folders --apply.')


def _valid_direction(data, old, new):
    if 'alias' in data:
        # Unlike spelling corrections, aliases can be unrelated names. Require
        # the explicit pair in the journal and the same request on every retry.
        return ('credit' not in data and data['alias'] == [old, new]
                and folders._key(old) != folders._key(new)
                and COMPILATION not in (compilation_credit(old), compilation_credit(new)))
    return _credit_move(old, new) if data.get('credit') is True else _target(old) == new


@lru_cache(maxsize=16)
def _read(path, stamp, root):
    data = layout.read(path)
    old, new = data['old'], data['new']
    if (data.get('library') != str(root) or path != _record(root, old)
            or not _valid(old) or not _valid(new) or old == new
            or not _valid_direction(data, old, new)
            or type(data.get('done')) is not bool or not isinstance(data.get('albums'), dict)):
        raise ValueError('Invalid artist move record.')
    for album, info in data['albums'].items():
        if (not _valid(album) or not sort._is_sha256(info['previous']) or not info['files']
                or type(info.get('duplicate')) is not bool
                or data['done'] and not all(sort._is_sha256(info.get(k)) for k in ('current', 'manifest'))):
            raise ValueError('Invalid album in artist move record.')
        sort._validate_payload_manifest(info['files'], case_sensitive=True)
        if 'earlier' in info:
            earlier = info['earlier']
            if not isinstance(earlier, dict) or not all(sort._is_sha256(earlier.get(key))
                                                       for key in ('manifest', 'sha256')):
                raise ValueError('Invalid destination ZIP in artist move record.')
    return data


def _move_for(folder):
    root = Path(sort.music_library_folder)
    if not folder.is_relative_to(root) or len(folder.relative_to(root).parts) != 2:
        return None
    old = folder.parent.name
    if os.path.lexists(folder):
        return None
    record = _record(root, old)
    if not os.path.lexists(record):
        return None
    data = _read(record, backup._stamp(record), root)
    if not data['done']:
        raise RuntimeError('Resume the interrupted artist folder repair with --artist-folders --apply.')
    info = data['albums'].get(folder.name)
    if not info:
        return None
    new = root/data['new']/folder.name
    sort._safe_directory(folder.parent, missing_ok=True)
    sort._safe_directory(new, missing_ok=True)
    return new, info


def live_folder(folder):
    seen = set()
    while move := _move_for(folder):
        if folder in seen:
            raise ValueError('Cyclic artist folder move.')
        seen.add(folder)
        folder = move[0]
    return folder


def historical_zip(root, row, retired):
    """Resolve the original ZIP only for a recorded move under this library."""
    if not row.get('library_root'):
        return None
    old = Path(row['library_root'])
    move = _move_for(old)
    if not move:
        return None
    folder, info = move
    expected = root/'Library'/old.parent.name/(old.name + '.zip')
    if str(expected) != row['library']['path']:
        return None
    retained = root/backup.RETAINED/old.parent.name/backup._retained_name(old.name, info['previous'])
    if _checked(retained, info['files'], retained=True)[0] != info['previous']:
        raise ValueError('Previous artist backup changed.')
    from mixie_partial_folders import live_path
    folder = live_path(folder)
    current = root/'Library'/folder.parent.name/(folder.name + '.zip')
    inventory, _, _ = backup.inspect_zip(current)
    still_owned = {n:h for n,h in info['files'].items() if retired.get(folder/n) != h}
    if not still_owned.items() <= inventory.items():
        raise ValueError('Current artist ZIP no longer covers the moved files.')
    return retained


def current_row(root, row):
    """Project a moved album for Quick check. Never edit the saved receipt."""
    if not row.get('library_root'):
        return row
    seen = set()
    while move := _move_for(Path(row['library_root'])):
        folder, info = move
        if folder in seen:
            raise ValueError('Cyclic artist folder move.')
        seen.add(folder)
        if (not info.get('current') or row.get('library_hashes') != info['files']
                or (row.get('library') or {}).get('entries', {}).get(backup.MANIFEST) != info['previous']):
            break
        current = dict(path=str(root/'Library'/folder.parent.name/(folder.name+'.zip')),
                       file_sha256=info['current'], entries={**info['files'], backup.MANIFEST:info['manifest']})
        row = {**row, 'library_root':str(folder), 'library':current}
    return row


def _difference(path, saved, files):
    """Identify the actual ZIP and the members that blocked a repair."""
    changed = {n for n in saved.keys() & files.keys() if saved[n] != files[n]}
    details = []
    for label, names in (('Only in ZIP', saved.keys() - files.keys()),
                         ('Only in folder', files.keys() - saved.keys()), ('Changed', changed)):
        if names:
            sample = ', '.join(sorted(names)[:5])
            details.append(f'  {label} ({len(names)}) · {sample}' + (' …' if len(names) > 5 else ''))
    return ValueError('\n'.join([f'Backup differs from the album. Kept {path}', *details]))


def _checked(path, files, *, retained=False):
    sort._safe_directory(path.parent)
    inventory, _, stamp = backup.inspect_zip(path, retained=retained)
    manifest = inventory.pop(backup.MANIFEST)
    if inventory != files:
        raise _difference(path, inventory, files)
    return manifest, stamp


def _history_path(root, archive, earlier):
    return root/backup.RETAINED/archive.parent.name/backup._retained_name(archive.stem, earlier['manifest'])


def _destination_history(root, archive, folder, files):
    """An older destination ZIP may have a different track naming convention."""
    saved, _, stamp = backup.inspect_zip(archive)
    manifest = saved.pop(backup.MANIFEST)
    if saved == files:
        return None
    removed, added = saved.keys() - files.keys(), files.keys() - saved.keys()
    if (not removed or len(removed) != len(added)
            or any(saved[n] != files[n] for n in saved.keys() & files.keys())
            or any(Path(n).suffix.lower() not in constants.music_file_types for n in removed | added)):
        raise _difference(archive, saved, files)
    # Pair exact bytes first, then compare all encoded frames for renamed,
    # retagged FLAC/MP3 files. Each archived and live file is usable once.
    exact, unmatched = backup._compare_names(saved, files)
    sources = {n:(folder/n, digest) for n,digest in files.items()}
    retagged = backup._retagged_tracks(archive, saved, sources, exact, unmatched)
    pairs = exact + retagged
    if ({a for a,b in pairs} != removed or {b for a,b in pairs} != added
            or any(Path(a).suffix.lower() != Path(b).suffix.lower() for a,b in pairs)):
        raise _difference(archive, saved, files)
    earlier = dict(manifest=manifest, sha256=sort.file_checksum(archive).hex())
    if backup._stamp(archive) != stamp:
        raise RuntimeError(f'Destination ZIP changed while comparing recordings. Kept {archive}')
    kept = _history_path(root, archive, earlier)
    sort._safe_directory(kept.parent, missing_ok=True)
    if os.path.lexists(kept):
        raise ValueError(f'Existing retained ZIP needs inspection. Kept {archive}')
    print(f'  Verified {len(pairs)} renamed tracks in {archive.parent.name}/{archive.name} '
          f'({len(exact)} identical files, {len(retagged)} identical audio streams).')
    print(f'  Retain the earlier ZIP in {kept.relative_to(root)} before publishing the new ZIP.')
    return earlier


def _preserve_destination(root, archive, earlier):
    """Retry safely on either side of the no-replace rename, before publishing."""
    kept = _history_path(root, archive, earlier)
    sort._safe_directory(kept.parent, create=True)
    if not os.path.lexists(kept):
        stamp = backup._stamp(archive)
        if sort.file_checksum(archive).hex() != earlier['sha256'] or backup._stamp(archive) != stamp:
            raise RuntimeError('The earlier destination ZIP changed. Stopped before replacing it.')
        layout.rename_noreplace(archive, kept)
        sort._sync_directory(kept.parent)
        sort._sync_directory(archive.parent)
    inventory, _, stamp = backup.inspect_zip(kept, retained=True)
    if (inventory[backup.MANIFEST] != earlier['manifest']
            or sort.file_checksum(kept).hex() != earlier['sha256'] or backup._stamp(kept) != stamp):
        raise RuntimeError('The retained destination ZIP did not verify.')
    return kept, stamp


def _publish(root, folder, files):
    return backup.publish(root, folder.parent.name, folder.name,
                          {n:(folder/n, digest) for n,digest in files.items()}, require_match=True)


def _scan(root, old, new):
    sort._safe_directory(old)
    sort._safe_directory(new, missing_ok=True)
    if new.exists() and old.samefile(new):
        raise ValueError('Case-only artist repair needs a case-sensitive Music Library.')
    if any(p != old and p != new and _target(p.name) == new.name
           for p in old.parent.iterdir() if _valid(p.name)):
        raise ValueError('More than one alternative artist spelling. Kept all artist folders.')
    for artist in (old.name, new.name):
        sort._safe_directory(root/'Library'/artist, missing_ok=True)
    sort._safe_directory(root/backup.RETAINED/old.name, missing_ok=True)
    albums = {}
    size = members = 0
    for folder in sorted(old.iterdir()):
        if not _valid(folder.name) or not folder.is_dir() or folder.is_symlink():
            raise ValueError(f'Unexpected item in artist folder. Kept {folder}')
        target = new/folder.name
        if (any(n.casefold() == folder.name.casefold() for n in albums)
                or new.exists() and any(p.name != folder.name and p.name.casefold() == folder.name.casefold()
                                        for p in new.iterdir())):
            raise ValueError(f'Ambiguous album spelling. Kept {folder}')
        files = sort.file_manifest(folder)
        if not any(Path(n).suffix.lower() in constants.music_file_types for n in files):
            raise ValueError(f'No supported music in {folder}. Kept this folder.')
        for name in files:
            layout.regular(folder/name)
        if any(os.path.lexists(singles._record(root, item)) for item in (folder, target)):
            raise ValueError(f'This album has earlier recording cleanup history. Kept {folder}')
        duplicate = os.path.lexists(target)
        if duplicate and sort.file_manifest(target) != files:
            raise ValueError(f'Conflicting editions or artwork. Kept both copies of {folder.name}.')
        if duplicate:
            for name in files:
                layout.regular(target/name)
        info = albums[folder.name] = dict(files=files, duplicate=duplicate)
        for item in (folder, target):
            archive = root/'Library'/item.parent.name/(item.name+'.zip')
            if os.path.lexists(archive):
                if item == folder:
                    _checked(archive, files)
                    continue
                earlier = _destination_history(root, archive, folder, files)
                if not earlier:
                    continue
                info['earlier'] = earlier
            size += sum((folder/name).stat().st_size for name in files)
            members += len(files) + 1
    data = dict(library=str(old.parent), old=old.name, new=new.name, albums=albums, done=False)
    return data, size, members


def _seal(root, old, albums):
    """Pin the original ZIP before changing any directory, including on a retry."""
    sort._safe_directory(old)
    if {p.name for p in old.iterdir()} != set(albums):
        raise RuntimeError(f'Album inventory changed during repair. Kept {old}.')
    for album, info in albums.items():
        source = old/album
        previous = root/'Library'/old.name/(album+'.zip')
        if not os.path.lexists(previous):
            _publish(root, source, info['files'])
        info['previous'], _ = _checked(previous, info['files'])
        saved = root/backup.RETAINED/old.name/backup._retained_name(album, info['previous'])
        if os.path.lexists(saved):
            raise ValueError(f'Existing recovery ZIP needs inspection. Kept {source}')


def _resume(root, path, data):
    library = Path(sort.music_library_folder)
    old, new = library/data['old'], library/data['new']
    sort._safe_directory(old, missing_ok=True)
    sort._safe_directory(new, create=True)
    for name, info in data['albums'].items():
        source, target, files = old/name, new/name, info['files']
        current = root/'Library'/new.name/(name+'.zip')
        previous = root/'Library'/old.name/(name+'.zip')
        retained = root/backup.RETAINED/old.name/backup._retained_name(name, info['previous'])
        saved = os.path.lexists(retained)
        if saved == os.path.lexists(previous):
            raise RuntimeError('Ambiguous previous backup. Stopped artist folder repair.')
        ident, stamp = _checked(retained if saved else previous, files, retained=saved)
        if ident != info['previous']:
            raise RuntimeError('The previous album backup changed.')
        if 'earlier' in info:
            earlier_path, earlier_stamp = _preserve_destination(root, current, info['earlier'])
        if os.path.lexists(current):
            _checked(current, files)
        if os.path.lexists(source) and not info['duplicate']:
            if os.path.lexists(target) or sort.file_manifest(source) != files:
                raise RuntimeError(f'Artist folder changed. Kept {source}.')
            layout.rename_noreplace(source, target)
            sort._sync_directory(new)
            sort._sync_directory(old)
        if sort.file_manifest(target) != files:
            raise RuntimeError(f'Album changed during artist folder repair: {target}')
        _, checksum, entries = _publish(root, target, files)
        manifest, current_stamp = _checked(current, files)
        if manifest != entries[backup.MANIFEST] or sort.file_checksum(current).hex() != checksum:
            raise RuntimeError('The new backup did not verify.')
        if 'earlier' in info and backup._stamp(earlier_path) != earlier_stamp:
            raise RuntimeError('Retained destination ZIP changed during artist folder repair.')
        info.update(current=checksum, manifest=manifest)
        sort._atomic_json(path, data)
        if not saved:
            sort._safe_directory(retained.parent, create=True)
            if backup._stamp(previous) != stamp or backup._stamp(current) != current_stamp:
                raise RuntimeError('Backup changed during artist folder repair.')
            layout.rename_noreplace(previous, retained)
            sort._sync_directory(retained.parent)
            sort._sync_directory(previous.parent)
        _, retained_stamp = _checked(retained, files, retained=True)
        if info['duplicate'] and os.path.lexists(source):
            # Never merge near matches or sweep up an unverified extra.
            remaining = sort.file_manifest(source)
            if not remaining.items() <= files.items() or sort.file_manifest(target) != files:
                raise RuntimeError('The duplicate album changed. Cleanup deferred.')
            for item, digest in remaining.items():
                duplicate, keeper = source/item, target/item
                revisions = backup._stamp(duplicate), backup._stamp(keeper)
                if (sort.file_checksum(keeper).hex() != digest or sort.file_checksum(duplicate).hex() != digest
                        or revisions != (backup._stamp(duplicate), backup._stamp(keeper))
                        or backup._stamp(current) != current_stamp or backup._stamp(retained) != retained_stamp):
                    raise RuntimeError('Music or backup changed. Cleanup deferred.')
                duplicate.unlink()
                sort._sync_directory(duplicate.parent)
            for directory, _, _ in os.walk(source, topdown=False):
                Path(directory).rmdir()
            sort._sync_directory(old)
        if sort.file_manifest(target) != files or sort.file_checksum(current).hex() != checksum:
            raise RuntimeError('Artist folder verification failed.')
        print(f'  Verified {target.relative_to(library)} and its current ZIP.', flush=True)
    for directory in (old, root/'Library'/old.name):
        sort._safe_directory(directory, missing_ok=True)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
            sort._sync_directory(directory.parent)
    if os.path.lexists(old):
        raise RuntimeError('Unexpected files remain in the original artist folder.')
    sort._sync_directory(library)
    if 'alias' in data:
        # Keep recovery active until the preference has been saved too. A
        # retry with no old directory rechecks all target files and archives.
        folders.link(old.name, new.name, apply=True)
    data['done'] = True
    sort._atomic_json(path, data)


def _pairs(library, groups, requested):
    pairs = {}
    links = folders.preferences(library)
    linked = set(links) | {folders._key(v) for v in links.values()}
    spellings = {}
    for path in sorted(library.iterdir()):
        if not _valid(path.name) or not (path.is_dir() or path.is_symlink()):
            continue
        owner = folders.credit_owner(path.name, groups)
        if requested and owner not in requested:
            continue
        if owner != path.name:
            if folders._key(path.name) in linked:
                raise ValueError(f'An existing artist alias conflicts with {path.name}.')
            preferred = owner if owner in groups else folders._named(library, owner).name
            preferred = spellings.setdefault(folders._key(preferred), preferred)
            if not _credit_move(path.name, preferred):
                raise ValueError(f'Conflicting artist preference for {path.name}.')
            pairs[path.name] = preferred
            continue
        if requested or path.name in groups:
            continue
        preferred = _target(path.name)
        if path.name != preferred and (compilation_credit(path.name) == COMPILATION
                                       or os.path.lexists(library/preferred)):
            pairs[path.name] = preferred
    return pairs


def _alias_pairs(library, alias, pending):
    source, destination = alias
    old, links, _ = folders.checked_alias(library, source, destination)
    key = folders._key(source)
    if pending:
        if len(pending) != 1 or any('alias' not in data or folders._key(data['old']) != key
                                    or data['new'] != destination for data in pending.values()):
            require_ready()
        original, = pending
        if old and old.name != original:
            raise ValueError('The original artist spelling changed during the merge.')
    elif old:
        original = old.name
    elif links.get(key) == destination:
        print(f'Already linked {source} → {destination}.')
        return {}
    else:
        raise ValueError('The source artist folder is missing. To link future imports, omit --merge.')
    if key in links and links[key] != destination:
        raise ValueError('The source artist already links to a different folder.')
    return {original: destination}


def repair(*, apply=False, group=(), alias=None):
    import mixie_finalizer as final
    library = sort._safe_directory(sort.music_library_folder)
    root = final._root()
    directory = sort._safe_directory(_directory(library), missing_ok=True)
    pending = {data['old']:data for data in records() if not data['done']}
    if alias is not None:
        if group:
            raise ValueError('An alias merge handles one artist pair at a time.')
        pairs = _alias_pairs(library, alias, pending)
        groups = ()
    else:
        if any('alias' in data for data in pending.values()):
            require_ready()
        groups = folders.group_settings(library, group)
        if group and any(data['new'] not in group for data in pending.values()):
            raise RuntimeError('Finish the interrupted repair with --artist-folders --apply first.')
        pairs = _pairs(library, groups, group)
        pairs.update({old:d['new'] for old,d in pending.items()})
    if set(pairs) & set(pairs.values()):
        raise ValueError('Artist moves would form a chain. Check the intended artist names.')
    # A target album may be absent today but proposed by two different
    # collaborations. Check those collisions before moving the first folder.
    planned = {}
    previews = {}
    size = members = 0
    for original in sorted(pairs, key=lambda name: (name not in pending, name)):
        preferred = pairs[original]
        old, new = library/original, library/preferred
        path = _record(library, original)
        if not _valid(original) or not _valid(preferred):
            raise ValueError('Invalid artist folder spelling.')
        if original in pending:
            data = pending[original]
            if data.get('credit') and credit_key(folders.credit_owner(original, groups)) != credit_key(preferred):
                raise ValueError('The saved collaboration move conflicts with the current artist preferences.')
        else:
            if os.path.lexists(path):
                raise ValueError(f'A previously corrected artist folder reappeared. Kept {old}.')
            data, needed, count = _scan(root, old, new)
            size += needed
            members += count
        for name, info in data['albums'].items():
            key = (folders._key(preferred), folders._key(name))
            proposed = (preferred, name, info['files'])
            if key in planned:
                if planned[key] != proposed:
                    raise ValueError(f'Conflicting albums would share {preferred}/{name}. Kept both copies.')
                if original not in pending:
                    info['duplicate'] = True
            planned[key] = proposed
        previews[original] = data
    if members:
        backup.require_space(root, size, members)
    if group:
        print(f'{"Remember" if apply else "Would remember"} for future collaborations: ' + ', '.join(group))
        if apply:
            folders.group_settings(library, group, apply=True)
    for original, data in previews.items():
        preferred = data['new']
        path = _record(library, original)
        print(f'{"Repair" if apply else "Would repair"} {original} → {preferred} · {len(data["albums"])} albums')
        if not apply:
            for name, info in data['albums'].items():
                action = 'Consolidate identical copies' if info['duplicate'] else 'Move album'
                print(f'  {action} · {name}')
            if alias is not None:
                print(f'  Would link {original} → {preferred} for future imports. Tags unchanged.')
        if apply:
            if original in pending:
                from copy import deepcopy
                data = deepcopy(data)
            else:
                _seal(root, library/original, data['albums'])
                if alias is not None:
                    data['alias'] = [original, preferred]
                elif _target(original) != preferred:
                    data['credit'] = True
                sort._safe_directory(directory, create=True)
                sort._atomic_json(path, data)
            _resume(root, path, data)
    if not pairs:
        print('No artist folders need moving.')
    return len(pairs)
