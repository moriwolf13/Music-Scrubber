"""Reconcile grouped inputs that were already present in a verified library album."""
from collections import defaultdict
import os
from pathlib import Path
import zipfile

from mutagen import MutagenError

from backups import library as backup, singles
import constants
from ingest import fingerprints as fp, ownership
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_staging as staging
import sort
import tag


def _candidates(row, folder):
    """Only an original grouped under a surviving output can be an extra."""
    entry = row.get('import_receipt') or {}
    plan = (entry.get('source_manifest') or {}).get('provenance') or {}
    if (plan.get('kind') != 'organized_album' or (entry.get('evidence') or {}).get('partial')
            or not row.get('library_hashes') or not row.get('receipt')
            or entry.get('receipt') != row['receipt']
            or not any(len(v) > 1 for v in plan.get('tracks', {}).values())):
        return {}
    prefix = row['import_name']
    staging.checked_plan(prefix, plan)
    sources = {s['name']: s['stage_hashes'] for s in row['sources']}
    owners = defaultdict(set)
    hashes = row['library_hashes']
    for key, mapping in entry['input_map'].items():
        leaf = Path(key).relative_to(prefix).as_posix()
        winner = final.live_path(mapping['destination'])
        name = winner.relative_to(folder).as_posix()
        if ('..' in winner.parts or not sort._is_sha256(hashes.get(name))
                or row['receipt'].get(mapping['destination']) != hashes[name]
                or mapping['destination_sha256'] != hashes[name]
                or mapping['source_sha256'] != plan['payload_hashes'][leaf]):
            raise ValueError('Grouped track has no verified library destination.')
        proof = plan.get('fingerprint_copies', {}).get(leaf)
        for origin in plan['tracks'][leaf]:
            if origin == plan['origins'][leaf]:
                continue
            delivery, member = origin.split('/', 1)
            digest = sources[delivery][member]
            if origin not in row['source_claims'][delivery]:
                raise ValueError('Unclaimed album copy.')
            if proof and proof['sources'][origin] != digest:
                raise ValueError('Grouped copy differs from its source proof.')
            # Earlier passes also group byte-identical audio with different
            # tags before fingerprinting. Both paths require a fresh audio check.
            owners[digest].add(name)
    outputs = {final.live_path(p) for p in row['receipt']}
    return {name: next(iter(owners[digest])) for name, digest in hashes.items()
            if len(owners.get(digest, ())) == 1 and folder / name not in outputs
            and Path(name).suffix.lower() in constants.music_file_types}


def _same_slot(folder, winner, extra):
    """Recheck the actual two files. Never use a filename or fingerprint as proof."""
    members = []
    labels = []
    album_artists = set()
    for name in (winner, extra):
        path = folder / name
        parts = Path(name).parts
        disc_folder = staging.DISC.fullmatch(parts[0]) if len(parts) == 2 else None
        if len(parts) != 1 and not disc_folder:
            return False
        layout.regular(path)
        row = tag.read_track_metadata(path)
        if not row:
            return False
        identity = ownership.song(row)
        disc, number = fp._position(row, name)
        if (not identity or not all(identity) or not number or not row.get('album')
                or (disc_folder and disc != int(disc_folder[1]))):
            return False
        if row.get('album_artist'):
            album_artists.add(tuple(ownership.words(v) for v in row['album_artist']))
        labels.append((identity, disc or 1, number, fp._rendition(row),
                       tuple(ownership.words(v) for v in row['album'])))
        handle = fp.File(path)
        if handle is None:
            return False
        members.append((name, (disc, number), fp._quality(handle, row)))
        if name == winner:
            channels, duration = handle.info.channels, handle.info.length
        elif channels != handle.info.channels or abs(duration - handle.info.length) > .05:
            return False
    kept, other = members
    if (labels[0] != labels[1] or len(album_artists) > 1
            or fp._copy_rank(kept)[:4] > fp._copy_rank(other)[:4]):
        return False
    return fp._full_copy((None, channels), kept, other, folder)


def _verified_zip(path, entries, *, retained=False):
    inventory, _, stamp = backup.inspect_zip(path, retained=retained)
    if inventory != entries:
        raise RuntimeError(f'Album backup no longer matches its receipt: {path.name}')
    return stamp


def _repair(row, folder, copies, live, *, apply):
    """Publish and verify both ZIPs before removing any working duplicate.

    The original archive and member proofs allow the same operation to resume
    after a stop between ZIP publication and any of the file removals.
    """
    root = final._root()
    artist, title = folder.parent.name, folder.name
    current = root / 'Library' / artist / (title + '.zip')
    previous = row['library']
    entries, before = previous['entries'], row['library_hashes']
    identity = entries[backup.MANIFEST]
    if (previous['path'] != str(current) or not sort._is_sha256(identity)
            or {k:v for k,v in entries.items() if k != backup.MANIFEST} != before):
        raise ValueError('The verified album ZIP is not bound to this folder.')
    retained = root / backup.RETAINED / artist / backup._retained_name(title, identity)
    missing = before.keys() - live.keys()
    if missing:
        retired = singles.verified_members(folder)
        if not missing <= copies.keys() or any(retired.get(k) != before[k] for k in missing):
            raise ValueError('Missing library files have no verified copy record.')
    if any(before.get(k) != v for k, v in live.items()):
        raise ValueError('Library files changed after import. Retest this album first.')
    for extra, winner in copies.items():
        if extra in live and not _same_slot(folder, winner, extra):
            raise ValueError(f'Could not reconfirm the complete recording and position of {extra}.')
    after = {name:digest for name,digest in before.items() if name not in copies}
    stamp = backup._stamp(current)
    if sort.file_checksum(current).hex() == previous['file_sha256']:
        _verified_zip(current, entries)
    else:
        # A retry after the replacement ZIP was committed. Never overwrite an
        # unexpected ZIP, even if the files still have the expected names.
        _verified_zip(retained, entries, retained=True)
        inventory, _, _ = backup.inspect_zip(current)
        if {k:v for k,v in inventory.items() if k != backup.MANIFEST} != after:
            raise RuntimeError('Current backup differs from the expected reduced album.')
    pending = {k:v for k,v in copies.items() if k in live}
    for extra, winner in pending.items():
        print(f"{'Consolidating' if apply else 'Would consolidate'} {extra} · keep {winner}", flush=True)
    if not apply:
        return len(pending)
    if sort.file_manifest(folder) != live or backup._stamp(current) != stamp:
        raise RuntimeError('Music or backup changed during copy comparison.')
    files = {name:(folder/name,digest) for name,digest in after.items()}
    path, checksum, updated = backup.publish(root, artist, title, files,
                                            grouped_copies={name:before[name] for name in copies})
    original_stamp = _verified_zip(retained, entries, retained=True)
    new_stamp = _verified_zip(current, updated)
    if (path != str(current) or sort.file_checksum(current).hex() != checksum
            or {k:v for k,v in updated.items() if k != backup.MANIFEST} != after
            or sort.file_manifest(folder) != live):
        raise RuntimeError('Stop before removal. The album or its backup changed.')

    # Reuse the protected history index so old imports can still account for
    # the removed bytes and backup housekeeping cannot retire their only ZIP.
    record_path = singles._record(root, folder)
    layout.directory(record_path.parent, create=True)
    record = layout.read(record_path) if os.path.lexists(record_path) else dict(album=str(folder), tracks={})
    if record.get('album') != str(folder):
        raise ValueError('Unexpected recording history.')
    group = record['tracks'].setdefault(identity, {})
    for extra, winner in copies.items():
        group[extra] = dict(kind='album_copy', owner=str(folder/winner), sha256=after[winner],
                            copy_sha256=before[extra])
    # Closed transactions and folder cleanup proofs pin the entire original
    # album row. Record the verified replacement beside the old ZIP proof.
    record['reduced'] = dict(previous=identity, library=dict(path=path, file_sha256=checksum, entries=updated))
    sort._atomic_json(record_path, record)
    if layout.read(record_path) != record:
        raise RuntimeError('The copy receipt did not verify.')
    for extra, winner in pending.items():
        source, owner = folder / extra, folder / winner
        revisions = [backup._stamp(target) for target in (source, owner)]
        if (sort.file_checksum(owner).hex() != after[winner] or sort.file_checksum(source).hex() != before[extra]
                or backup._stamp(current) != new_stamp or backup._stamp(retained) != original_stamp
                or revisions != [backup._stamp(target) for target in (source, owner)]):
            raise RuntimeError('A recording or ZIP changed before copy removal.')
        source.unlink()
        sort._sync_directory(source.parent)
    if sort.file_manifest(folder) != after or sort.file_checksum(current).hex() != checksum:
        raise RuntimeError('Recheck the library and backup before continuing.')
    count = sum(Path(n).suffix.lower() in constants.music_file_types for n in after)
    print(f'Library and current ZIP verified · {title} · {count} tracks. Previous ZIP: {retained}', flush=True)
    return len(pending)


def reconcile(folders, *, apply=False, deferred=None):
    """Caller holds the ingest lock. Limit work to albums with grouped inputs."""
    from backups.artist_folders import current_row
    state = final._state()
    if state['active']:
        if deferred is not None:
            print('Library copy cleanup deferred until active cleanup finishes.')
            return 0
        raise RuntimeError('Finish the active cleanup before reconciling library copies.')
    by_folder = defaultdict(list)
    root = final._root()
    for row in state['finalized'].values():
        if row.get('library_root'):
            row = current_row(root, row)
            by_folder[Path(row['library_root'])].append(row)
    library = sort._safe_directory(sort.music_library_folder)
    total = 0
    for folder in sorted(folders):
        try:
            parts = folder.relative_to(library).parts
            if len(parts) != 2 or not all(sort._safe_name(p) for p in parts):
                raise ValueError('Choose a single Artist/Album folder inside Music Library.')
            rows = by_folder[folder]
            work = [(r, c) for r in rows if (c := _candidates(r, folder))]
            if not work:
                continue
            live = sort.file_manifest(folder)
            if not any(c.keys() & live.keys() for _,c in work):
                continue
            exact = [(r,c) for r,c in work if r['library_hashes'] == live]
            if not exact and any(r['library_hashes'] == live for r in rows):
                continue
            options = exact or [(r,c) for r,c in work if live.items() < r['library_hashes'].items()
                                and r['library_hashes'].keys() - live.keys() <= c.keys()]
            if not options or any(c != options[0][1] for _,c in options):
                raise ValueError('Library inventory changed or its copy records disagree. Retest this album first.')
            # A later delivery can reuse the same name and album inventory.
            # Only a receipt bound to the current source occurrence may act.
            for index, (row, copies) in enumerate(options):
                try:
                    final._validate_shared_originals(row)
                    break
                except (RuntimeError, ValueError):
                    if index == len(options) - 1:
                        raise
            total += _repair(row, folder, copies, live, apply=apply)
        except (ValueError, OSError, RuntimeError, MutagenError, zipfile.BadZipFile, KeyError, TypeError) as error:
            if deferred is not None:
                message = f'{folder.name}: Library copy cleanup deferred. {error}'
                deferred.append(message)
                print(message, flush=True)
            elif isinstance(error, (KeyError, TypeError, MutagenError)):
                raise ValueError(f'Invalid recording or copy receipt for {folder.name}: {error}') from error
            else:
                raise
    return total
