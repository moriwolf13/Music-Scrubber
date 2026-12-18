"""Keep evidence for superseded singles and grouped album copies.

A single may already have a finalization receipt. Its source ZIP and the
surviving album recording must both verify before honoring that receipt.
"""
import hashlib
import os
from pathlib import Path

import constants
import mixie_archive_layout as layout
import backups.library as backup
import sort


def _record(root, album):
    key = hashlib.sha256(os.fsencode(album)).hexdigest()
    return layout.state(root).parent / 'single-receipts' / (key + '.json')


def _publish(root, album):
    files = {name: (album / name, digest) for name, digest in sort.file_manifest(album).items()}
    return backup.publish(root, album.parent.name, album.name, files)[2]


def reduced_snapshots(root, album, files, rows):
    """For the offline check only. The caller still checks ZIP and import hashes."""
    path = _record(root, album)
    if not os.path.lexists(path):
        return []
    record = layout.read(path)
    reduced = record.get('reduced') or {}
    previous = reduced.get('previous')
    group = (record.get('tracks') or {}).get(previous)
    if record.get('album') != str(album) or not sort._is_sha256(previous) or not group:
        return []
    matches = []
    for row in rows:
        prior = row.get('library_hashes') or {}
        entries = (row.get('library') or {}).get('entries') or {}
        if (entries.get(backup.MANIFEST) != previous or not files.items() < prior.items()
                or {k:v for k,v in entries.items() if k != backup.MANIFEST} != prior):
            continue
        removed = prior.keys() - files.keys()
        if all(group.get(name, {}).get('kind') == 'album_copy'
               and group[name].get('copy_sha256') == prior[name] for name in removed):
            matches.append({**row, 'library':reduced['library'], 'library_hashes':files})
    return matches


def _verify_owner(root, library, album, proof, *, member=None, previous=None, checked=None):
    from mixie_partial_folders import live_path
    owner = live_path(proof['owner'])
    same_album = proof.get('kind') == 'album_copy'
    if (not owner.is_relative_to(library) or '..' in owner.parts or owner.is_relative_to(album) != same_album
            or len(owner.relative_to(library).parts) < 3):
        raise ValueError('Invalid album recording path.')
    if same_album:
        name = owner.relative_to(album).as_posix()
        if (name == member or Path(name).suffix.lower() not in constants.music_file_types
                or Path(member).suffix.lower() not in constants.music_file_types
                or previous.get(name) != proof['sha256'] or previous.get(member) != proof['copy_sha256']):
            raise ValueError('Invalid same-album recording proof.')
    sort._safe_directory(owner.parent)
    if (owner.is_symlink() or not owner.is_file()
            or sort.file_checksum(owner).hex() != proof['sha256']):
        raise ValueError('The album recording no longer verifies.')
    artist, title, *parts = owner.relative_to(library).parts
    archive = root / 'Library' / artist / (title + '.zip')
    if checked is not None and archive in checked:
        inventory, stamp = checked[archive]
        if backup._stamp(archive) != stamp:
            raise RuntimeError('Album backup changed during recording verification.')
    else:
        inventory, _, stamp = backup.inspect_zip(archive)
        if checked is not None:
            checked[archive] = inventory, stamp
    if inventory.get('/'.join(parts)) != proof['sha256']:
        raise ValueError('The album recording backup no longer verifies.')


def verified_members(album):
    """Map absent recordings to verified hashes from their original ZIP."""
    import archive
    root = Path(archive.backup_folder)
    library = Path(sort.music_library_folder)
    if not album.is_relative_to(library) or len(album.relative_to(library).parts) != 2:
        return {}
    path = _record(root, album)
    if not os.path.lexists(path):
        return {}
    record = layout.read(path)
    if record.get('album') != str(album) or not record.get('tracks'):
        raise ValueError('Invalid single receipt.')
    result = {}
    # A whole duplicate delivery may refer to the same album ZIP for every
    # song. Share a readback only within this verification call.
    checked = {}
    for digest, group in record['tracks'].items():
        if not sort._is_sha256(digest):
            raise ValueError('Invalid single ZIP identity.')
        retained = root / backup.RETAINED / album.parent.name / backup._retained_name(album.name, digest)
        current = root / 'Library' / album.parent.name / (album.name + '.zip')
        use_retained = os.path.lexists(retained)
        inventory, _, _ = backup.inspect_zip(retained if use_retained else current, retained=use_retained)
        if inventory[backup.MANIFEST] != digest:
            raise ValueError('The previous single ZIP changed.')
        for name, proof in group.items():
            if name == backup.MANIFEST or name not in inventory:
                raise ValueError('Single member missing from its backup.')
            if not os.path.lexists(album / name):
                _verify_owner(root, library, album, proof, member=name, previous=inventory, checked=checked)
                result[name] = inventory[name]
        if not os.path.lexists(album) and group:
            result.update({k: v for k, v in inventory.items() if k != backup.MANIFEST
                           and Path(k).suffix.lower() not in constants.music_file_types})
    return result


def consolidate(album, tracks, matches, same_audio):
    """Only remove a working duplicate after both library albums pass readback."""
    import mixie_finalizer as final
    library = sort._safe_directory(sort.music_library_folder)
    root = final._root()
    snapshot = sort.file_manifest(album)
    expected = {album / name for name in snapshot
                if Path(name).suffix.lower() in constants.music_file_types}
    if not matches or set(tracks) != expected or not set(matches) <= expected:
        raise ValueError('The single track list changed.')
    path = _record(root, album)
    record = layout.read(path) if os.path.lexists(path) else dict(album=str(album), tracks={})
    if record.get('album') != str(album):
        raise ValueError('Unexpected single receipt.')
    proofs = {}
    for owner in set(matches.values()):
        artist, title, *_ = owner.relative_to(library).parts
        _publish(root, library / artist / title)
    for track, owner in matches.items():
        proof = dict(owner=str(owner), sha256=sort.file_checksum(owner).hex())
        if not same_audio(track, owner):
            return
        _verify_owner(root, library, album, proof)
        proofs[track.relative_to(album).as_posix()] = proof

    inventory = _publish(root, album)
    if (sort.file_manifest(album) != snapshot or
            {n: h for n, h in inventory.items() if n != backup.MANIFEST} != snapshot):
        raise RuntimeError('Single changed during consolidation.')
    record['tracks'].setdefault(inventory[backup.MANIFEST], {}).update(proofs)
    layout.directory(path.parent, create=True)
    sort._atomic_json(path, record)
    whole = len(tracks) == len(matches)
    # Delete only the members just verified. New files appearing inside the
    # folder must never be swept up in a recursive deletion.
    for proof in proofs.values():
        _verify_owner(root, library, album, proof)
    for name in sorted(snapshot if whole else proofs):
        target = album / name
        sort._safe_directory(target.parent)
        if target.is_symlink() or sort.file_checksum(target).hex() != snapshot[name]:
            raise RuntimeError('Single changed before consolidation.')
        target.unlink()
        sort._sync_directory(target.parent)
    if whole:
        for parent, _, _ in os.walk(album, topdown=False):
            if not any(Path(parent).iterdir()):
                Path(parent).rmdir()
        sort._sync_directory(album.parent)
    else:
        _publish(root, album)
    print(f'Kept {len(matches)} confirmed recording(s) on their albums. Updated {album.name}.')
