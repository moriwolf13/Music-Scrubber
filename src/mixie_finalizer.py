"""Verified album ZIPs and resumable, source-bound finalization for import-first.

Never treat an import-only receipt as cleanup permission. Only an independently
validated output receipt, a verified per-album library ZIP, and a durable quarantine journal permit source removal.
Shared directories can release independently verified album folders. Other
deliveries stay intact until every track has been accounted for.
Source cleanup additionally requires explicit allow_source_cleanup=True.

All calls are made under MIXIE's existing process-wide ingest_session lock.
"""
from __future__ import annotations

from collections import defaultdict
from contextvars import ContextVar
from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import zipfile

from mutagen import MutagenError

import constants
import mixie_shared_originals
import mixie_progress as progress_events
import mixie_archive_layout as layout
import sort
from mixie_partial_folders import live_path
import tag


LEDGER_NAME = '.mixie-finalization.json'
MANIFEST_NAME = 'mixie-archive-manifest.json'
SHARED_UNRESOLVED = ('Shared source still has unresolved album(s); '
                     'verified albums archived independently, full original and staging retained.')
SHARED_UNCLAIMED = 'Shared source has unaccounted audio; full original and staging retained.'
QUARANTINE_NAME = '.mixie-finalization-quarantine'
SHARED_ORIGINALS_FORMAT = 'shared_originals_v1'  # historical receipts
LIBRARY_ONLY_FORMAT = 'library_only_v1'


_observed = ContextVar('verified_album_archives', default=None)


@contextmanager
def observed_archives():
    proofs = {'archived':set(), 'quarantined':set(), 'purged':set(), 'library_snapshots':set(),
              'library_folders':set(), 'album_folders':set()}
    token = _observed.set(proofs)
    try:
        yield proofs
    finally:
        _observed.reset(token)


def _observe(issue, row):
    proofs = _observed.get()
    if proofs is not None:
        proofs['archived'].add((issue['import_name'], tuple(sorted(issue['tracks']))))
        if row.get('library_root'):
            proofs['library_folders'].add(Path(row['library_root']))


def _observe_cleanup(phase, transaction):
    report = _observed.get()
    if report is not None:
        report[phase].update(source['name'] for source in transaction['sources'])


def _sha(path):
    return sort.file_checksum(path).hex()


def _durable_json(path, state):
    sort._atomic_json(path, state)


def _root():
    from archive import _backup_root, backup_folder
    destination = Path(backup_folder).resolve()
    if any(destination.is_relative_to(Path(root).resolve()) or Path(root).resolve().is_relative_to(destination) for root in (
            sort.inbox_folder, sort.staging_folder, sort.original_store(), sort.music_library_folder)):
        raise RuntimeError('Archive storage cannot be inside Inbox, staging, or Music Library.')
    return _backup_root()


def _state_path():
    return layout.ledger(_root())


def _state():
    path = _state_path()
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError('Unsafe finalization journal.')
    if not path.exists():
        return {'version': 1, 'active': None, 'completed': {}, 'finalized': {}}
    result = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(result, dict) or result.get('version') != 1
            or not isinstance(result.get('completed'), dict)
            or not isinstance(result.get('finalized', {}), dict)
            or (result.get('active') is not None and not isinstance(result['active'], dict))):
        raise RuntimeError('Invalid finalization journal; refuse cleanup.')
    result.setdefault('finalized', {})  # Existing v1 whole-source journals remain recoverable.
    if any(not sort._is_sha256(identity) or not isinstance(row, dict)
           or row.get('fingerprint') != identity for identity, row in result['finalized'].items()):
        raise RuntimeError('Invalid finalized album receipt ledger.')
    return result


def _write(state):
    _durable_json(_state_path(), state)


def _safe_filename(name):
    return sort._safe_name(name) and not name.startswith('.')


def _proof_path(path):
    from ingest.ownership import historical
    return historical(live_path(path))


def _relative_output(receipt, retired=None):
    """Find the exact Artist/Album root from receipt audio, not download names."""
    root = sort._safe_directory(sort.music_library_folder)
    tracks = []
    for row in receipt.get('input_map', {}).values():
        target = row.get('destination')
        if not isinstance(target, str):
            raise RuntimeError('Incomplete verified import mapping.')
        path = Path(target).absolute()
        if (_proof_path(path).is_symlink() or not path.is_relative_to(root)
                or (not _proof_path(path).is_file() and path not in (retired or {}))):
            raise RuntimeError('Verified import is no longer present under Music Library.')
        rel = path.relative_to(root)
        if len(rel.parts) < 3 or not all(_safe_filename(value) for value in rel.parts[:2]):
            raise RuntimeError('Music Library album must be nested Artist/Album.')
        tracks.append(rel.parts[:2])
    if not tracks or len(set(tracks)) != 1:
        raise RuntimeError('Import receipt has inconsistent Artist/Album destinations.')
    artist, album = tracks[0]
    album_root = sort._safe_directory(_proof_path(root / artist / album), missing_ok=bool(retired))
    for target in receipt['receipt']:
        path = Path(target).absolute()
        if not path.is_relative_to(root / artist / album) or _proof_path(path).is_symlink():
            raise RuntimeError('Album receipt crosses the verified album boundary.')
    return artist, album, album_root


def _claimed_audio(name, tracks, payload):
    if not isinstance(tracks, list) or not tracks or len(set(tracks)) != len(tracks):
        raise RuntimeError('Invalid or overlapping album source claims.')
    claimed = set()
    for track in tracks:
        if (not isinstance(track, str) or '\\' in track
                or any(part in ('', '.', '..') for part in track.split('/'))
                or Path(track).is_absolute() or Path(track).parts[0] != name):
            raise RuntimeError('Invalid album source claim.')
        relative = Path(track).relative_to(name).as_posix()
        if relative not in payload or Path(relative).suffix.casefold() not in constants.music_file_types:
            raise RuntimeError('Album claims missing or non-audio source files.')
        claimed.add(relative)
    return claimed


def _complete_source(name, tracks, *, allow_partial=False):
    """Verify the immutable full delivery, even when only some audio is claimed."""
    if not sort._safe_name(name):
        raise RuntimeError('Invalid staged import name.')
    provenance = sort.staging_provenance(name, verify_payload=False)
    if provenance is None:
        raise RuntimeError('Legacy stage needs explicit provenance reconciliation before cleanup.')
    stage = sort._safe_directory(sort.delivery_folder(provenance))
    inbox = sort._safe_directory(sort.inbox_folder)
    source = inbox / provenance['source_name']
    if provenance.get('staging_input') and os.path.lexists(source):
        raise RuntimeError('A staging-only receipt cannot take ownership of an Inbox download.')
    if source.is_symlink() or source.parent != inbox:
        raise RuntimeError('Original Inbox delivery is missing or unsafe.')
    if os.path.lexists(source):
        sort._verify_provenance_source(provenance, source)
    payload = provenance['payload_hashes']
    present = {relative for relative in payload if Path(relative).suffix.casefold() in constants.music_file_types}
    claimed = _claimed_audio(name, tracks, payload)
    if not present or (not allow_partial and present != claimed):
        raise RuntimeError('Shared source contains additional or unaccounted audio; retain it staged.')
    if sort.file_manifest(stage) != payload:
        raise RuntimeError('Staged source payload changed.')
    # _verify_provenance_source already hashed the full original snapshot and
    # compared it to these pins. Do not immediately hash that same unit again;
    # archive publication and every cleanup phase independently revalidate it.
    original = (dict(payload) if provenance['source_kind'] == 'directory'
                else {provenance['source_name']: provenance['source_sha256']})
    return {
        'name': name, 'source_name': provenance['source_name'],
        'source_kind': provenance['source_kind'], 'source_hashes': original,
        'stage_hashes': payload, 'source': str(source), 'stage': str(stage),
        'provenance': provenance,
    }


def _archive_entries_library(folder):
    contents = sort.file_manifest(folder)
    if not contents:
        raise RuntimeError('No Music Library files to archive.')
    return {key: (folder / key, value) for key, value in contents.items()}, {'type': 'corrected_library'}


def _zip_inventory(destination):
    if destination.is_symlink() or not destination.is_file() or not stat.S_ISREG(destination.stat().st_mode):
        raise RuntimeError('Unsafe or absent archive.')
    return sort.zip_manifest(destination)


def _write_zip(root, artist, album, files, descriptor, *, existing_only=False):
    import backups.library as mixie_library_backup
    if root != 'Library' or descriptor != {'type': 'corrected_library'}:
        raise ValueError('Only finished Music Library albums can be archived.')
    return mixie_library_backup.publish(_root(), artist, album, files, existing_only=existing_only)


def _validate_shared_originals(row, batch=None):
    """Bind each album's exact input claims to complete immutable deliveries."""
    if batch is None:
        batch = _SharedOriginalBatchProof()
    originals, sources, claims = row['originals'], row['sources'], row['source_claims']
    if (set(originals) != {'format', 'deliveries'}
            or originals['format'] not in (SHARED_ORIGINALS_FORMAT, LIBRARY_ONLY_FORMAT)
            or not isinstance(sources, list) or not sources or not isinstance(claims, dict)
            or not isinstance(originals['deliveries'], dict)):
        raise RuntimeError('Invalid shared-originals album references.')
    by_name = {source['name']: source for source in sources}
    if (len(by_name) != len(sources) or set(by_name) != set(claims)
            or set(by_name) != set(originals['deliveries'])):
        raise RuntimeError('Shared-originals delivery references omit or add a source.')
    for name, source in by_name.items():
        _check_source_record(source, archived_row=row)
        reference = originals['deliveries'][name]
        expected = {relative: source['stage_hashes'][relative]
                    for relative in _claimed_audio(name, claims[name], source['stage_hashes'])}
        if not isinstance(reference, dict) or reference.get('claimed_audio_sha256') != expected:
            raise RuntimeError('Shared-originals track inventory differs from album source claims.')
        if set(reference) == {'unavailable', 'claimed_audio_sha256'} and reference['unavailable'] == 'inbox_absent':
            # _validate_archives verifies the corrected album ZIP (or a legacy
            # snapshot), including this receipt's output paths and checksums.
            continue
        elif originals['format'] == LIBRARY_ONLY_FORMAT:
            if set(reference) != {'claimed_audio_sha256'}:
                raise RuntimeError('Invalid library-only source claim.')
        elif set(reference) == {'library_retest','claimed_audio_sha256'}:
            import mixie_retest_report
            if not reference['library_retest'] or mixie_retest_report.reference(source,reference['library_retest']) != reference['library_retest']:
                raise RuntimeError('Retest recovery image does not prove the original input.')
        elif set(reference) == {'archive', 'claimed_audio_sha256'}:
            # The shared-archive descriptor checks the configured Inbox
            # boundary but its identity depends only on the pinned bytes.
            # Use a read-only copy after _check_source_record validated both
            # locations. Never rewrite ownership or a cleanup transaction.
            expected = Path(sort.inbox_folder) / source['source_name']
            check = source if Path(source['source']) == expected else {**source, 'source': str(expected)}
            batch.validate(check, reference['archive'])
        else:
            raise RuntimeError('Invalid shared-originals delivery reference.')
    provenance = row['import_receipt']['source_manifest'].get('provenance') or {}
    if provenance.get('kind') == 'organized_album':
        import ingest.finalize_staging as mixie_staging_finalize
        mixie_staging_finalize.validate_owner(row, by_name)
        return
    owner = by_name[row['import_name']]
    entry = row['import_receipt']
    if (row['tracks'] != sorted(claims[owner['name']])
            or entry.get('tracks') != row['tracks']
            or entry.get('source_manifest') != {'import_name': owner['name'],
                'payload_hashes': owner['stage_hashes'], 'provenance': owner['provenance']}
            or not isinstance(entry.get('input_map'), dict)
            or set(entry['input_map']) != set(row['tracks'])):
        raise RuntimeError('Shared-originals owner differs from the verified import receipt.')
    for relative, mapping in entry['input_map'].items():
        leaf = Path(relative).relative_to(owner['name']).as_posix()
        if (not isinstance(mapping, dict) or mapping.get('source_sha256') != owner['stage_hashes'].get(leaf)
                or mapping.get('destination_sha256') != row['receipt'].get(mapping.get('destination'))):
            raise RuntimeError('Shared-originals tracks differ from the verified input/output mapping.')


def archived_library_path(path):
    """A whole-album archive also pins library files absent from the individual purchase receipts."""
    state = _state()
    relative = path.relative_to(Path(sort.music_library_folder).absolute())
    root = Path(sort.music_library_folder).absolute().joinpath(*relative.parts[:2])
    name = path.relative_to(root).as_posix()
    rows = list(state['finalized'].values())
    for txn in [*state['completed'].values(), state.get('active')]:
        if txn:
            rows.extend(txn.get('albums') or [txn])
    for row in rows:
        if any(live_path(p) == path for p in (row.get('receipt') or {})):
            return True
        if row.get('library_root') and live_path(row['library_root']) == root and name in (row.get('library_hashes') or {}):
            return True
        if row.get('library_root') is None and any(live_path(p).is_relative_to(root) for p in (row.get('receipt') or {})):
            # Legacy journals can predate per-member inventory pins.
            return True
    return False


def _library_snapshot_present(folder, archived, current):
    """Old snapshots may gain only outputs individually pinned by subsequent purchases."""
    if current == archived:
        return True
    if any(current.get(key) != value for key,value in archived.items()):
        return False
    extra = {str(folder/key):value for key,value in current.items() if key not in archived}
    import mixie
    entries = list(mixie._verified_imports().values())
    entries.extend(row.get('import_receipt') for row in _state()['finalized'].values())
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('evidence_version') != 2:
            continue
        evidence = entry.get('evidence') or {}
        purchase = evidence.get('album_purchase') or {}
        receipt = entry.get('receipt')
        count = purchase.get('supplied_tracks')
        provenance = evidence.get('provenance')
        legacy = count == 1 and provenance == 'independently_verified_partial' and evidence.get('partial') is True
        verified_merge = (purchase.get('folder_merge_version') == 1 and type(count) is int and count > 0
                          and provenance in ('independently_verified','independently_verified_partial','source_consistent')
                          and type(evidence.get('partial')) is bool)
        if (not isinstance(receipt, dict) or not purchase.get('folder') or live_path(purchase['folder']) != folder
                or purchase.get('verified_outputs') != receipt or not (legacy or verified_merge)):
            continue
        live = {str(live_path(p)):v for p,v in receipt.items()}
        if not extra.keys() & live.keys():
            continue
        manifest = entry.get('source_manifest') or {}
        issue = {'import_name': manifest.get('import_name'), 'tracks': entry.get('tracks')}
        try:
            if (not manifest.get('provenance') or len(issue['tracks']) != count
                    or _relative_output(entry)[2] != folder):
                continue
            mixie._validate_input_map(entry, issue, manifest)
        except (KeyError, TypeError, ValueError, RuntimeError, OSError):
            continue
        for path in extra.keys() & live.keys():
            if sort._is_sha256(live[path]) and extra[path] == live[path]:
                del extra[path]
        if not extra:
            return True
    return False


@lru_cache(maxsize=2)
def _snapshot_inventory(path, stamp):
    inventory = _zip_inventory(path)
    if _SharedOriginalBatchProof._stamp(path) != stamp:
        raise RuntimeError('Library backup changed during verification.')
    identity = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    if path.name != f'MusicLibrary-{identity[:16]}.zip':
        raise RuntimeError('Library backup inventory differs from its name.')
    return identity, inventory


def _snapshot_record(path):
    import archive
    if path.parent != archive._operational_backup('library-snapshots') or path.is_symlink():
        raise RuntimeError('Library snapshot is outside the configured backup folder.')
    with progress_events.task(scope='Full Music Library backup'):
        identity, inventory = _snapshot_inventory(path, _SharedOriginalBatchProof._stamp(path))
    return {'scope': 'library_snapshot', 'path': str(path), 'inventory_sha256': identity}, inventory


def _validate_snapshot(row):
    record = row['library']
    actual, inventory = _snapshot_record(Path(record['path']))
    artist, album, folder = _relative_output(row['import_receipt'])
    receipt = row['import_receipt']['receipt']
    if any(row['library_hashes'].get(Path(live_path(p)).relative_to(live_path(row['library_root'])).as_posix()) != digest
           for p, digest in receipt.items()):
        raise RuntimeError('Verified output is missing from the library snapshot receipt.')
    if (record != actual or folder != _proof_path(row['library_root'])
            or not row['library_hashes'] or not all(
                inventory.get(f'{artist}/{album}/{name}') == digest
                for name, digest in row['library_hashes'].items())):
        raise RuntimeError('Library backup does not cover this verified album.')


def _changed_members(expected, current):
    changes = []
    for label, names in (('missing', expected.keys() - current.keys()),
                         ('added', current.keys() - expected.keys()),
                         ('changed', {name for name in expected.keys() & current.keys()
                                      if expected[name] != current[name]})):
        if names:
            shown = sorted(names)[:4]
            more = len(names) - len(shown)
            changes.append(label + ' ' + ', '.join(shown) + (f' (+{more})' if more else ''))
    return ' / '.join(changes)


def _current_import_proves(path, digest):
    """Only an actual source-to-output mapping can corroborate a retagged file."""
    import mixie
    for entry in mixie._verified_imports().values():
        if entry.get('evidence_version') != 2:
            continue
        manifest = entry.get('source_manifest') or {}
        if not manifest.get('provenance') or not any(
                _proof_path(target) == path and value == digest
                for target, value in (entry.get('receipt') or {}).items()):
            continue
        try:
            issue = {'import_name': manifest['import_name'], 'tracks': entry['tracks']}
            mixie._validate_input_map(entry, issue, manifest)
            if any(_proof_path(record['destination']) == path and record['destination_sha256'] == digest
                   for record in entry['input_map'].values()):
                return True
        except (KeyError, ValueError, RuntimeError, OSError):
            continue
    return False


def _recheck_library_members(row, folder, current, *, prepare):
    """Bridge an immutable historical ZIP and a separately verified current album ZIP."""
    import mixie_album_purchase as purchase
    import mixie_artwork as art
    from media.streams import open_audio as File
    archived = row['library_hashes']
    changed = {name for name in archived.keys() & current.keys() if archived[name] != current[name]}
    if not changed or archived.keys() - current.keys() or not row.get('import_receipt'):
        return {}
    artist, album, _ = _relative_output(row['import_receipt'])
    library = row['library']
    revisions = {}
    with zipfile.ZipFile(library['path']) as saved, tempfile.TemporaryDirectory() as tmp:
        for name in sorted(changed):
            path = folder / name
            if path.suffix.lower() not in constants.music_file_types or path.is_symlink():
                return {}
            member = f'{artist}/{album}/{name}' if library.get('scope') == 'library_snapshot' else name
            if member not in saved.namelist():
                return {}
            original = Path(tmp) / ('archived' + path.suffix)
            with saved.open(member) as source, original.open('wb') as target:
                shutil.copyfileobj(source, target)
            if _sha(original) != archived[name] or not purchase.same_recording_bytes(original, path):
                return {}
            if not _current_import_proves(path, current[name]):
                before, now = tag.read_track_metadata(original), tag.read_track_metadata(path)
                if not before or not now:
                    return {}
                fields = [key for key in before.keys() | now.keys() if key != 'path']
                if (any(before.get(key) != now.get(key) for key in fields)
                        or art.picture_inventory(File(original)) != art.picture_inventory(File(path))):
                    return {}
            if _sha(path) != current[name]:
                raise RuntimeError(f'{path.name} changed during library verification.')
            revisions[name] = current[name]
    if not _library_snapshot_present(folder, {**archived, **revisions}, current):
        return {}
    files = {name: (folder / name, digest) for name, digest in current.items()}
    if prepare:
        _verified_revisions(row, revisions)
    _write_zip('Library', artist, album, files, {'type': 'corrected_library'}, existing_only=not prepare)
    if sort.file_manifest(folder) != current:
        raise RuntimeError('Music Library album changed while verifying its revision.')
    if prepare:
        print('Reverified library audio and backup: ' + ', '.join(sorted(revisions)), flush=True)
    return revisions


def _verified_revisions(row, updates=None):
    """Keep only hashes for verified tag revisions. Never trust a ZIP to re-pin itself."""
    identity = row.get('library', {}).get('file_sha256')
    if not identity:
        return {}
    path = layout.state(_root()) / 'verified-revisions.json'
    records = layout.read(path) if os.path.lexists(path) else {}
    values = records.get(identity, {})
    if not isinstance(values, dict) or any(n not in row['library_hashes'] or not sort._is_sha256(h)
                                           for n, h in values.items()):
        raise ValueError('Invalid library revision record.')
    if updates:
        layout.directory(path.parent, create=True)
        values = records[identity] = {**values, **updates}
        sort._atomic_json(path, records)
    return values


def _validate_archives(transaction, batch=None, *, prepare_revisions=False):
    # Every album's Library ZIP and every referenced original delivery must
    # verify before the complete physical source can move or resume purging.
    rows = transaction.get('albums') or [transaction]
    if not isinstance(rows, list) or not rows:
        raise RuntimeError('Invalid finalization archive rows.')
    # A new batch on each call preserves fresh verification at every
    # destructive cleanup / crash-recovery checkpoint.
    if batch is None:
        batch = _SharedOriginalBatchProof()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('receipt'), dict) or not row['receipt']:
            raise RuntimeError('Invalid finalization output receipt.')
        originals = row['originals']
        shared = isinstance(originals, dict) and 'format' in originals
        if shared:
            _validate_shared_originals(row, batch)
        from backups.singles import verified_members
        retired = {}
        if row.get('library_root'):
            album = live_path(row['library_root'])
            retired = {album / name: digest for name, digest in verified_members(album).items()}
        refreshed = None
        accepted = {}
        archives = (('library', 'Library'),) if shared else (
            ('originals', 'Originals'), ('library', 'Library'))
        for key, category in archives:
            record = row[key]
            if key == 'library' and isinstance(record, dict) and record.get('scope') == 'library_snapshot':
                _validate_snapshot(row)
                continue
            if (not isinstance(record, dict) or not isinstance(record.get('path'), str)
                    or not isinstance(record.get('entries'), dict) or not record['entries']
                    or not sort._is_sha256(record.get('file_sha256'))):
                raise RuntimeError('Invalid finalization archive record.')
            path = Path(record['path'])
            sort._safe_directory(path.parent, missing_ok=key == 'library')
            if layout.active(_root()) and len(path.relative_to(_root() / category).parts) != 2:
                raise RuntimeError(f'{category} ZIP is outside its artist folder.')
            if (not path.is_absolute() or '..' in path.parts or not path.is_relative_to(_root() / category)
                    or path.suffix != '.zip' or path.is_symlink()):
                raise RuntimeError(f'Unsafe finalization {key} archive.')
            moved = None
            if key == 'library' and not os.path.lexists(path):
                from backups.artist_folders import historical_zip
                moved = historical_zip(_root(), row, retired)
                if moved:
                    path = moved
                    refreshed = {**record, 'path': str(path)}
            if _sha(path) == record['file_sha256']:
                if _zip_inventory(path) != record['entries']:
                    raise RuntimeError(f'Finalization {key} archive no longer verifies.')
            else:
                # Recompression and adding tracks may replace a ZIP. Require each
                # pinned member and verify the entire replacement independently.
                if key != 'library' or not row.get('library_hashes'):
                    raise RuntimeError(f'Finalization {key} archive no longer verifies.')
                import backups.library as mixie_library_backup
                inventory, compressed, _ = mixie_library_backup.inspect_zip(path, retained=bool(moved))
                accepted = _verified_revisions(row)
                effective = {**row['library_hashes'], **accepted}
                if retired:
                    effective = {n: h for n, h in effective.items() if retired.get(album / n) != h}
                if (not compressed or
                        {k: v for k, v in record['entries'].items() if k != MANIFEST_NAME} != row['library_hashes']
                        or not effective.items() <= inventory.items()):
                    raise RuntimeError('Replacement ZIP does not cover this album receipt.')
                refreshed = {**record, 'path': str(path), 'entries': inventory}
        revised_files = {}
        if row.get('library_root') is not None:
            original_root = live_path(row['library_root'])
            library_root = sort._safe_directory(_proof_path(row['library_root']), missing_ok=bool(retired))
            current = sort.file_manifest(library_root) if library_root.exists() else {}
            current.update({p.relative_to(album).as_posix(): h for p, h in retired.items()
                            if p.relative_to(album).as_posix() in row['library_hashes']})
            for name in row['library_hashes'].keys()-current.keys():
                leaf = Path(name)
                if leaf.is_absolute() or '..' in leaf.parts:
                    raise RuntimeError('Invalid archived member path.')
                original = original_root/leaf
                retained = _proof_path(original)
                if retained!=original and retained.is_file() and not retained.is_symlink():
                    current[name] = _sha(retained)
            if not Path(row['library_root']).is_relative_to(sort._safe_directory(sort.music_library_folder)):
                raise RuntimeError('Library receipt is outside Music Library.')
            baseline = {**row['library_hashes'], **accepted}
            revised_files = {library_root / name: digest for name, digest in accepted.items()}
            if not _library_snapshot_present(library_root, baseline, current):
                try:
                    revisions = _recheck_library_members({**row, 'library_hashes': baseline}, library_root,
                                                         current, prepare=prepare_revisions)
                except (OSError, ValueError, MutagenError, subprocess.SubprocessError) as error:
                    raise RuntimeError(f'Music Library album inventory changed in {library_root.name}: '
                                       f'{_changed_members(row["library_hashes"], current)}. {error}') from error
                if not revisions:
                    differences = _changed_members(row['library_hashes'], current)
                    raise RuntimeError(f'Music Library album inventory changed in {library_root.name}: {differences}. '
                                       'Compare the named library file with its album backup, then retry backup / cleanup.')
                revised_files.update({library_root / name: digest for name, digest in revisions.items()})
                if row['library'].get('scope') != 'library_snapshot':
                    accepted.update(revisions)
                    archive = refreshed or row['library']
                    refreshed = {**archive, 'entries': _zip_inventory(Path(archive['path']))}
        for target, digest in row['receipt'].items():
            path = _proof_path(target)
            if path in retired and retired[path] == digest:
                continue
            sort._safe_directory(path.parent)
            if (not path.is_absolute() or '..' in path.parts
                    or not Path(target).is_relative_to(sort._safe_directory(sort.music_library_folder))
                    or path.is_symlink() or not path.is_file() or _sha(path) != revised_files.get(path, digest)):
                raise RuntimeError(f'Verified Music Library file changed: {path}. Cleanup is pending.')
        if 'fingerprint' in row:
            if row['receipt'] != row['import_receipt']['receipt'] or not row['sources']:
                raise RuntimeError('Finalized import mapping differs from its archive receipt.')
            if row['library'].get('scope') != 'library_snapshot':
                library_desc = _archive_descriptor(refreshed or row['library'], 'corrected_library')
                artist, album, library_root = _relative_output(row['import_receipt'], retired)
                covered = {p.relative_to(library_root).as_posix(): h for p, h in retired.items()}
                covered.update(library_desc['sha256'])
                if (library_root != _proof_path(row['library_root'])
                        or not {**row['library_hashes'], **accepted}.items() <= covered.items()
                        or library_desc.get('artist') != artist or library_desc.get('album') != album):
                    raise RuntimeError('Finalized Library ZIP differs from its import receipt.')
            if not shared:
                # Retain the exact validation rules for existing per-album ZIPs;
                # recognizing old proof must not rewrite or migrate it.
                original_desc = _originals_coverage([row], row['sources'])[0][1]
                claims = {source['name']: {relative: source['stage_hashes'][relative]
                          for relative in _claimed_audio(source['name'], row['source_claims'][source['name']],
                                                         source['stage_hashes'])} for source in row['sources']}
                if (original_desc.get('claimed_audio_sha256') != claims
                        or original_desc.get('artist') != artist or original_desc.get('album') != album):
                    raise RuntimeError('Finalized Originals ZIP differs from its source or library receipt.')


def _item_manifest(path, kind):
    if kind == 'directory':
        return sort.file_manifest(path)
    return {path.name: _sha(path)}


def _check_source_item(source, original, *, kind, purging=False):
    if source.is_symlink() or not source.exists() or (kind == 'directory' and not source.is_dir()) or (
            kind != 'directory' and not source.is_file()):
        raise RuntimeError('Source disappeared during finalization.')
    sort._safe_directory(source.parent)
    actual = _item_manifest(source, kind)
    # Only a durable purge marker permits files already deleted by an interrupted
    # rmtree to be absent. Every surviving byte still needs its original pin.
    if ((not purging and actual != original)
            or any(original.get(name) != digest for name, digest in actual.items())):
        raise RuntimeError('Source bytes changed since verified backup.')


def _quarantine_root(identifier):
    backup = layout.ops(_root(), QUARANTINE_NAME, create=True)
    if not isinstance(identifier, str) or len(identifier) != 64 or any(c not in '0123456789abcdef' for c in identifier):
        raise RuntimeError('Invalid transaction identifier.')
    return sort._safe_directory(backup / identifier, create=True)


def _historical_inbox(source):
    """The original default Inbox is known, even without a settings history.

    Only an absent, private delivery can use the old path as evidence. Derive
    both paths locally. Neither location can become a move or deletion target.
    """
    name = source['source_name']
    previous = Path(sort.script_folder) / constants.inbox_folder_name
    current = Path(sort.inbox_folder)
    proof = source['provenance']
    if (not sort._safe_name(name) or source['source'] != str(previous / name)
            or previous == current or proof.get('album_storage') != 'private'
            or proof.get('source_name') != name or proof.get('import_name') != source['name']
            or source['stage'] != str(sort.delivery_folder(proof))):
        raise RuntimeError('Source does not match the current Inbox or original default Inbox.')
    for folder in (previous, current):
        sort._safe_directory(folder, missing_ok=True)
        try:
            (folder / name).lstat()
        except FileNotFoundError:
            continue
        raise RuntimeError('A delivery exists in the current or previous Inbox. Both kept.')


def _check_source_record(source, *, archived_row=None, stage_only=False):
    """The journal cannot redefine a delivery's immutable staging provenance."""
    name, original_name = source['name'], source['source_name']
    if not sort._safe_name(name) or not sort._safe_name(original_name):
        raise RuntimeError('Invalid cleanup source name.')
    for field, root, leaf in (('source', sort.inbox_folder, original_name),
                              ('stage', sort.delivery_folder(source['provenance']).parent, name)):
        parent = sort._safe_directory(root, missing_ok=archived_row is not None)
        if Path(source[field]) != parent / leaf:
            if field != 'source' or (archived_row is None and not stage_only):
                raise RuntimeError('Finalization source escaped the configured folder.')
            _historical_inbox(source)
    provenance = sort.staging_provenance(name, verify_payload=False)
    closed = False
    if archived_row is not None and provenance != source['provenance']:
        # Only a historical album proof may refer to a superseded inventory.
        # Every live move or purge still requires the exact current inventory.
        from ingest.album_cleanup import retired
        if retired(archived_row, source, provenance):
            closed = True
            provenance = source['provenance']
    if (provenance is None or provenance != source['provenance']
            or provenance['source_name'] != original_name
            or provenance['source_kind'] != source['source_kind']
            or provenance['payload_hashes'] != source['stage_hashes']):
        raise RuntimeError('Finalization source provenance changed.')
    if provenance.get('staging_input') and os.path.lexists(source['source']):
        raise RuntimeError('A staging-only receipt cannot take ownership of an Inbox download.')
    expected = (source['stage_hashes'] if source['source_kind'] == 'directory'
                else {original_name: provenance['source_sha256']})
    if source['source_hashes'] != expected:
        raise RuntimeError('Finalization original inventory differs from provenance.')
    return closed


def _check_retained_source(source, *, stage_only=False):
    _check_source_record(source, stage_only=stage_only)
    if not stage_only:
        _check_source_item(Path(source['source']), source['source_hashes'], kind=source['source_kind'])
    _check_source_item(Path(source['stage']), source['stage_hashes'], kind='directory')


def _cleanup_items(txn, quarantined, *, working=None):
    items, names = [], {'inbox': set(), 'stage': set()}
    for source in txn['sources']:
        _check_source_record(source, stage_only=source['name'] in txn.get('stage_only', ()))
        for category, path_field, name_field, expected_field, kind in (
                ('inbox', 'source', 'source_name', 'source_hashes', source['source_kind']),
                ('stage', 'stage', 'name', 'stage_hashes', 'directory')):
            if category == 'inbox' and source['name'] in txn.get('stage_only', ()):
                continue
            leaf = source[name_field]
            if leaf in names[category]:
                raise RuntimeError('Overlapping physical cleanup sources.')
            names[category].add(leaf)
            items.append((Path(source[path_field]), quarantined / category / leaf,
                          source[expected_field], kind))
    if working is not None:
        names['working'] = working.finished
        for leaf in sorted(working.finished):
            items.append((working.view / leaf, quarantined / 'working' / leaf,
                          {leaf: working.plan['payload_hashes'][leaf]}, 'file'))
    _check_quarantine(quarantined, names)
    return items


def _check_quarantine(quarantined, names):
    if {path.name for path in quarantined.iterdir()} - set(names):
        raise RuntimeError('Unexpected finalization quarantine contents.')
    for category, expected in names.items():
        folder = sort._safe_directory(quarantined / category, create=True)
        if {path.name for path in folder.iterdir()} - expected:
            raise RuntimeError('Unaccounted files in finalization quarantine.')


def _check_cleanup_items(items, *, purging):
    # Preflight EVERY item before moving or deleting any of its siblings.
    for live, held, expected, kind in items:
        if os.path.lexists(held):
            _check_source_item(held, expected, kind=kind, purging=purging)
            if os.path.lexists(live):
                raise RuntimeError('Both live and quarantined copies exist; cleanup stopped.')
        elif os.path.lexists(live):
            if purging:
                raise RuntimeError('Unexpected live source during purge.')
            _check_source_item(live, expected, kind=kind)
        elif not purging:
            raise RuntimeError('Missing source and quarantine copy; cleanup stopped.')


def _check_cleanup_claims(txn):
    rows = txn.get('albums') or [txn]
    if not any('source_claims' in row for row in rows):
        return  # Backwards-compatible recovery of already prepared v1 journals.
    stage_only = set(txn.get('stage_only', ()))
    if not stage_only <= {s['name'] for s in txn['sources']}:
        raise RuntimeError('Unknown staging-only cleanup source.')
    claimed = defaultdict(set)
    for row in rows:
        for name, tracks in row['source_claims'].items():
            source = next((source for source in txn['sources'] if source['name'] == name), None)
            if source is None:
                raise RuntimeError('Cleanup claim has no physical source.')
            if 'sources' in row and not any(saved == source for saved in row['sources']):
                raise RuntimeError('Album backup and cleanup transaction pin different physical sources.')
            reference = row.get('originals', {}).get('deliveries', {}).get(name, {})
            if reference.get('unavailable') and name not in stage_only:
                raise RuntimeError('Unarchived Inbox copy cannot be retired.')
            leaves = _claimed_audio(name, tracks, source['stage_hashes'])
            if claimed[name] & leaves:
                raise RuntimeError('Two finalized albums claim the same source audio.')
            claimed[name].update(leaves)
    for source in txn['sources']:
        audio = {name for name in source['stage_hashes']
                 if Path(name).suffix.casefold() in constants.music_file_types}
        if not audio or claimed[source['name']] != audio:
            raise RuntimeError('Shared source has unaccounted audio; cleanup blocked.')


def _resume_transaction(state, *, allow_source_cleanup=False):
    txn = state['active']
    if txn is None or not allow_source_cleanup:
        return False
    if txn.get('phase') not in ('prepared', 'purging'):
        raise RuntimeError('Unknown finalization cleanup phase.')
    if txn.get('scope') == 'album_folders':
        from ingest.album_cleanup import resume
        return resume(state)
    working = None
    if txn.get('scope') == 'loose_files':
        from ingest import loose_cleanup
        working = loose_cleanup.resume_view(state)
    elif 'scope' in txn:
        raise RuntimeError('Unknown cleanup scope.')
    _validate_archives(txn)
    _check_cleanup_claims(txn)
    quarantined = _quarantine_root(txn['id'])
    items = _cleanup_items(txn, quarantined, working=working)
    categories = ('inbox', 'stage', 'working') if working else ('inbox', 'stage')
    _purge_items(state, quarantined, items, categories=categories)
    if working:
        loose_cleanup.finish(working, txn['albums'])
    fields = ('id', 'sources', 'albums') if txn.get('albums') else ('id', 'originals', 'library', 'receipt', 'sources')
    state['completed'][txn['id']] = {key: deepcopy(txn[key]) for key in fields}
    if txn.get('stage_only'):
        state['completed'][txn['id']]['stage_only'] = list(txn['stage_only'])
    state['active'] = None
    _write(state)
    _observe_cleanup('purged',txn)
    return True


def _purge_items(state, quarantined, items, *, categories=('inbox', 'stage'), progress=None):
    """Move only preflighted paths, then verify all backups again before deletion."""
    txn = state['active']
    purging = txn['phase'] == 'purging'
    _check_cleanup_items(items, purging=purging)
    for live, held, expected, kind in items:
        if os.path.lexists(live):
            _check_source_item(live, expected, kind=kind)
            os.rename(live, held)
            sort._sync_directory(live.parent)
            sort._sync_directory(held.parent)
            _check_source_item(held, expected, kind=kind)
    # Recheck the entire held inventory, not just the last item moved.
    _check_cleanup_items(items, purging=purging)
    if not purging:
        txn['phase'] = 'purging'
        _write(state)
        if txn.get('scope') != 'album_folders':
            _observe_cleanup('quarantined',txn)
    if progress:
        progress('All folders accounted for. Rechecking library ZIPs before deletion.')
    _validate_archives(txn)
    _check_cleanup_items(items, purging=True)
    for _live, held, expected, kind in items:
        if os.path.lexists(held):
            _check_source_item(held, expected, kind=kind, purging=True)
            if kind == 'directory':
                shutil.rmtree(held)
            else:
                held.unlink()
            sort._sync_directory(held.parent)
    for category in categories:
        (quarantined / category).rmdir()
    quarantined.rmdir()
    sort._sync_directory(quarantined.parent)


def resume_cleanup(*, allow_source_cleanup=False):
    """Resume protected cleanup only with explicit source-mutation authorization."""
    if type(allow_source_cleanup) is not bool:
        raise ValueError('allow_source_cleanup must be an explicit boolean.')
    return _resume_transaction(_state(), allow_source_cleanup=allow_source_cleanup)


def _group_members(albums, index):
    grouped = defaultdict(list)
    for key in albums:
        root = key
        if index is not None:
            root = index.source(key) or key
        grouped[root].append(key)
    return list(grouped.values())




class _SharedOriginalBatchProof:
    """Reuse a complete shared-archive verification only during ONE locked run.

    This is an in-memory acceleration, not a new cleanup proof or a persistent
    trust flag. Every reuse rechecks the published journal, the pinned object
    identity and the file/directory safety constraints. A changed file stamp
    forces fresh SHA256 and ZIP-member verification. Destructive cleanup and
    recovery independently construct fresh proof sets at each transaction
    checkpoint, so cached ingest-time evidence never authorizes deletion.
    """

    def __init__(self):
        self._proofs = {}
        self._published = {}

    @staticmethod
    def _stamp(path, peer=None):
        metadata = mixie_shared_originals._regular(path, peer)
        return (metadata.st_dev, metadata.st_ino, metadata.st_mode,
                metadata.st_nlink, metadata.st_size, metadata.st_mtime_ns,
                metadata.st_ctime_ns)

    def _current(self, source, record):
        store = mixie_shared_originals
        descriptor = store.delivery_descriptor(source)
        shared, identity, journal, partial = store._layout(_root(), descriptor)
        blob = store._check_record(shared, identity, descriptor, record)
        saved = store._read_journal(journal, shared, identity, descriptor)
        if (saved is None or saved['state'] != 'published'
                or store._json(saved['archive']) != store._json(record)):
            raise RuntimeError('Shared-originals journal no longer matches its published pin.')
        partial_present = os.path.lexists(partial)
        signatures = (self._stamp(blob, partial), self._stamp(journal),
                      self._stamp(partial, blob) if partial_present else None)
        key = (identity, store._json(record))
        return descriptor, key, signatures

    def validate(self, source, record):
        descriptor, key, signatures = self._current(source, record)
        if self._proofs.get(key) != signatures:
            # Includes full SHA256, complete ZIP inventory and (for original
            # ZIP deliveries) validation of the nested original ZIP payload.
            mixie_shared_originals.validate_archive(_root(), source, record)
            verified_descriptor, key, signatures = self._current(source, record)
            if verified_descriptor != descriptor:
                raise RuntimeError('Shared-originals descriptor changed during verification.')
            self._proofs[key] = signatures
        return descriptor



FINALIZATION_ERRORS = (ValueError, OSError, RuntimeError, KeyError, TypeError, zipfile.BadZipFile)


def _fingerprint(service, issue, manifest):
    return service.completion_fingerprint(issue['import_name'], service._source_rows(issue, manifest), manifest)


def _verified_entry(service, issue, records):
    manifest = service.completion_source_manifest(issue)
    fingerprint = _fingerprint(service, issue, manifest)
    entry = records.get(fingerprint)
    if isinstance(entry, dict):
        try:
            # This manifest was freshly inventoried above. The library-only
            # validator checks its exact mapping and live outputs without a
            # second adjacent scan of every staged sibling.
            service._validate_library_only_entry(entry, issue, manifest)
            return fingerprint, entry
        except FINALIZATION_ERRORS as error:
            raise RuntimeError(f'Import receipt is stale; source/library output no longer verifies: {error}') from error
    if any(row['import_name'] == issue['import_name'] and row['tracks'] == sorted(issue['tracks'])
           and ((manifest.get('provenance') or {}).get('kind') != 'organized_album'
                or row['import_receipt']['source_manifest']['provenance'] == manifest['provenance'])
           for row in _state()['finalized'].values()):
        raise RuntimeError('Finalized album receipt is stale; source or output verification changed.')
    return None


def _source_references(sources, claims):
    """Persist ownership of each staged input, without archiving its bytes."""
    originals = {'format': LIBRARY_ONLY_FORMAT, 'deliveries': {}}
    for source in sources:
        name = source['name']
        _check_source_record(source)
        claimed = _claimed_audio(name, claims[name], source['stage_hashes'])
        reference = {'claimed_audio_sha256': {relative: source['stage_hashes'][relative] for relative in sorted(claimed)}}
        if not os.path.lexists(source['source']):
            reference['unavailable'] = 'inbox_absent'
        originals['deliveries'][name] = reference
    return originals


def _archive_album(service, issue, fingerprint, entry, sources, claims, *, batch=None, delivery_artist=None):
    import mixie_events
    mixie_events.emit('backup_album', album=issue['album'], scope='Album backup')
    with progress_events.task(issue['album'], 'Album backup'):
        return _archive_album_files(service, issue, fingerprint, entry, sources, claims,
                                    batch=batch, delivery_artist=delivery_artist)


def _archive_album_files(service, issue, fingerprint, entry, sources, claims, *, batch=None, delivery_artist=None):
    """Publish a durable album receipt; this never authorizes physical cleanup.

    Record source hashes for ownership checks only. Unresolved siblings keep
    their physical delivery until all of its audio is accounted for.
    """
    if batch is None:
        batch = _SharedOriginalBatchProof()
    sources = sorted(sources, key=lambda source: (source['source_name'], source['name']))
    identity = {'fingerprint': fingerprint, 'import_name': issue['import_name'],
                'tracks': sorted(issue['tracks']), 'import_receipt': deepcopy(entry),
                'sources': deepcopy(sources), 'source_claims': deepcopy(claims),
                'source_cleanup': 'retained_until_whole_source_cleanup'}
    state = _state()
    if state['active'] is not None:
        raise RuntimeError('Previous cleanup transaction has not recovered.')
    previous = state['finalized'].get(fingerprint)
    if previous is not None:
        if any(previous.get(key) != value for key, value in identity.items()):
            raise RuntimeError('Finalized album receipt is stale; review required.')
        _validate_archives(previous, batch=batch, prepare_revisions=True)
        for source in sources:
            _check_retained_source(source, stage_only=not os.path.lexists(source['source']))
        _observe(issue, previous)
        return previous, False
    artist, album_name, library_folder = _relative_output(entry)
    library_files, library_desc = _archive_entries_library(library_folder)
    for output, digest in entry['receipt'].items():
        relative = live_path(output).relative_to(library_folder).as_posix()
        if library_files.get(relative, (None, None))[1] != digest:
            raise RuntimeError('Album archive candidates differ from verified import receipt.')
    originals = _source_references(sources, claims)
    library_path, library_sha, library_manifest = _write_zip('Library', artist, album_name, library_files, library_desc)
    library = {'path': library_path, 'file_sha256': library_sha, 'entries': library_manifest}
    row = {**identity, 'originals': originals, 'library': library,
           'library_root': str(library_folder),
           'library_hashes': {name: digest for name, (_path, digest) in library_files.items()},
           'receipt': dict(entry['receipt'])}
    _validate_archives(row, batch=batch)
    for source in sources:
        ref = originals['deliveries'][source['name']]
        if 'unavailable' in ref:
            _check_retained_source(source, stage_only=True)
        else:
            _check_retained_source(source)
    if not service.is_library_import_verified(issue, {fingerprint: entry}):
        raise RuntimeError('Verified import changed during finalization.')
    state['finalized'][fingerprint] = row
    _write(state)  # Archive completion is durable even if later source cleanup fails.
    _observe(issue, row)
    proofs = _observed.get()
    if proofs is not None and library.get('scope') == 'library_snapshot':
        proofs['library_snapshots'].add(library['path'])
    return row, True


def _archive_descriptor(record, kind):
    """Bind archive metadata to the already independently checked ZIP inventory."""
    if not isinstance(record, dict) or not isinstance(record.get('entries'), dict):
        raise RuntimeError('Invalid historical archive record.')
    with zipfile.ZipFile(record['path']) as saved:
        raw = saved.read(MANIFEST_NAME)
    descriptor = json.loads(raw)
    entries = {name: digest for name, digest in record['entries'].items() if name != MANIFEST_NAME}
    if (record['entries'].get(MANIFEST_NAME) != hashlib.sha256(raw).hexdigest()
            or not isinstance(descriptor, dict) or descriptor.get('version') != 1
            or descriptor.get('type') != kind or descriptor.get('sha256') != entries or not entries):
        raise RuntimeError('Historical archive manifest differs from its pinned inventory.')
    return descriptor


def _originals_coverage(rows, sources):
    """Verify directory partitions or untouched containers cover every source."""
    labels = {source['name']: (f'{index + 1:02d}-' + hashlib.sha256(source['name'].encode()).hexdigest()[:10])
              for index, source in enumerate(sorted(sources, key=lambda source: (source['source_name'], source['name'])))}
    by_name = {source['name']: source for source in sources}
    covered, partitions = {name: {} for name in by_name}, []
    for row in rows:
        descriptor = _archive_descriptor(row['originals'], 'untouched_originals')
        deliveries = descriptor.get('deliveries')
        if not isinstance(deliveries, list) or not deliveries:
            raise RuntimeError('Historical Originals ZIP has no delivery identity.')
        expected, parts = {}, {}
        for delivery in deliveries:
            if not isinstance(delivery, dict) or not sort._safe_name(delivery.get('import_name')):
                raise RuntimeError('Invalid historical delivery identity.')
            name = delivery['import_name']
            source = by_name.get(name)
            payload = delivery.get('payload_sha256')
            if (source is None or name in parts or delivery.get('label') != labels[name]
                    or delivery.get('original_name') != source['source_name']
                    or delivery.get('source_kind') != source['source_kind']
                    or not isinstance(payload, dict) or not payload
                    or any(source['stage_hashes'].get(key) != digest for key, digest in payload.items())):
                raise RuntimeError('Historical Originals ZIP differs from committed delivery provenance.')
            prefix = 'deliveries/' + labels[name] + '/'
            if source['source_kind'] == 'directory':
                original = payload
            else:
                if payload != source['stage_hashes']:
                    raise RuntimeError('Historical container payload provenance is incomplete.')
                original = source['source_hashes']
            expected.update({prefix + relative: digest for relative, digest in original.items()})
            covered[name].update(original)
            parts[name] = set(payload)
        if (set(parts) != set(by_name)
                or descriptor['sha256'] != expected):
            raise RuntimeError('Historical Originals ZIP has unaccounted or missing source bytes.')
        partitions.append((parts, descriptor))
    if any(covered[source['name']] != source['source_hashes'] for source in sources):
        raise RuntimeError('Historical Originals ZIPs omit part of the physical delivery.')
    return partitions


def _legacy_album_finalized(service, issue, state):
    """Read-only recognition of the two original v10j completed journal shapes.

    Missing payloads alone prove nothing. Require the old transaction identity,
    surviving committed provenance, exact independent import mappings, both ZIP
    inventories and current output bytes. Never migrate or repair history here.
    """
    if state['active'] is not None:
        return False
    records = service._verified_imports()
    for identifier, transaction in state['completed'].items():
        try:
            if not isinstance(transaction, dict) or not sort._is_sha256(identifier) or transaction.get('id') != identifier:
                continue
            sources = transaction['sources']
            if not isinstance(sources, list) or not sources:
                continue
            if set(transaction) == {'id', 'sources', 'albums'}:
                rows = transaction['albums']
                if not isinstance(rows, list) or len(rows) < 2 or len(sources) != 1:
                    continue
                identity = {'source': sources[0], 'albums': rows}
            elif set(transaction) == {'id', 'sources', 'originals', 'library', 'receipt'}:
                rows = [{key: transaction[key] for key in ('originals', 'library', 'receipt')}]
                identity = {'sources': sources, 'receipt': transaction['receipt'],
                            'original': transaction['originals']['file_sha256'],
                            'library': transaction['library']['file_sha256']}
            else:
                continue  # A damaged modern receipt cannot downgrade to legacy authority.
            if (any(not isinstance(row, dict) or set(row) != {'originals', 'library', 'receipt'} for row in rows)
                    or hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest() != identifier):
                continue
            for source in sources:
                _check_source_record(source)
                if any(os.path.lexists(source[field]) for field in ('source', 'stage')):
                    raise RuntimeError('Historical source has reappeared; do not assume it was purged.')
            by_name = {source['name']: source for source in sources}
            if len(by_name) != len(sources) or issue['import_name'] not in by_name:
                continue
            held_root = layout.ops(_root(), QUARANTINE_NAME)
            if os.path.lexists(held_root / identifier):
                continue
            _validate_archives(transaction)
            partitions = _originals_coverage(rows, sources)
            claimed, matched = defaultdict(set), False
            for row, (parts, original_desc) in zip(rows, partitions):
                candidates = []
                for fingerprint, entry in records.items():
                    if not isinstance(entry, dict) or entry.get('receipt') != row['receipt']:
                        continue
                    manifest = entry.get('source_manifest')
                    if not isinstance(manifest, dict):
                        continue
                    source = by_name.get(manifest.get('import_name'))
                    if source is None or manifest != {'import_name': source['name'],
                            'payload_hashes': source['stage_hashes'], 'provenance': source['provenance']}:
                        continue
                    owned = {'import_name': source['name'], 'tracks': entry.get('tracks')}
                    if _fingerprint(service, owned, manifest) != fingerprint:
                        continue
                    service._validate_library_only_entry(entry, owned, manifest)
                    candidates.append((fingerprint, entry, owned))
                if len(candidates) != 1:
                    raise RuntimeError('Historical album mapping is missing or ambiguous.')
                fingerprint, entry, owned = candidates[0]
                name = owned['import_name']
                leaves = _claimed_audio(name, owned['tracks'], by_name[name]['stage_hashes'])
                original_audio = {relative for relative in parts[name]
                                  if Path(relative).suffix.casefold() in constants.music_file_types}
                if (not leaves <= original_audio or claimed[name] & leaves
                        or (by_name[name]['source_kind'] == 'directory' and leaves != original_audio)):
                    raise RuntimeError('Historical album source claims differ from its Originals ZIP.')
                claimed[name].update(leaves)
                artist, album, library_root = _relative_output(entry)
                library_desc = _archive_descriptor(row['library'], 'corrected_library')
                if (any(descriptor.get('artist') != artist or descriptor.get('album') != album
                        for descriptor in (original_desc, library_desc))
                        or library_desc['sha256'] != sort.file_manifest(library_root)):
                    raise RuntimeError('Historical Library ZIP differs from the current album inventory.')
                if name == issue['import_name'] and sorted(owned['tracks']) == sorted(issue['tracks']):
                    matched = _fingerprint(service, issue, entry['source_manifest']) == fingerprint
            # Shared old transactions had disjoint claims covering the entire
            # unit. Single-row duplicate transactions pin their owner's full album.
            if matched and all(claimed[name] == {relative for relative in by_name[name]['stage_hashes']
                    if Path(relative).suffix.casefold() in constants.music_file_types} for name in claimed):
                return True
        except FINALIZATION_ERRORS:
            continue
    return False


def is_album_finalized(service, issue, *, expected_fingerprint=None):
    """True only for a live, validated archive pair and its exact source receipt.

    Retained shared sources count as finalized, not as physically purged. A stale
    archive, output inventory, source, or provenance record invalidates this proof.
    Callers may use this to remove archive-pending work without rescanning audio.
    """
    try:
        state = _state()
        for fingerprint, row in state['finalized'].items():
            if expected_fingerprint is not None and expected_fingerprint != fingerprint:
                continue
            if row['import_name'] != issue['import_name'] or row['tracks'] != sorted(issue['tracks']):
                continue
            entry = row['import_receipt']
            manifest = entry['source_manifest']
            if (manifest.get('provenance') or {}).get('kind') == 'organized_album':
                from mixie_staging import provenance
                current = provenance(issue['import_name'], verify_payload=False)
                if current is not None and current != manifest['provenance']:
                    continue
                import ingest.finalize_staging as mixie_staging_finalize
                mixie_staging_finalize.validate_owner(row, {s['name']:s for s in row['sources']})
            else:
                if (row['receipt'] != entry['receipt'] or not row['sources']
                        or row['source_claims'].get(issue['import_name']) != sorted(issue['tracks'])
                        or set(row['source_claims']) != {source['name'] for source in row['sources']}):
                    return False
                owner = next(source for source in row['sources'] if source['name'] == issue['import_name'])
                if owner['provenance'] != manifest['provenance'] or owner['stage_hashes'] != manifest['payload_hashes']:
                    return False
            if os.path.lexists(Path(sort.staging_folder) / issue['import_name']):
                if service.completion_source_manifest(issue) != manifest:
                    return False
            if _fingerprint(service, issue, manifest) != fingerprint:
                return False
            service._validate_library_only_entry(entry, issue, manifest)
            _validate_archives(row)
            closed = [_check_source_record(source, archived_row=row) for source in row['sources']]
            if closed == [True]:
                return not os.path.lexists(Path(sort.staging_folder) / issue['import_name'])
            if all(os.path.lexists(source['stage']) for source in row['sources']):
                for source in row['sources']:
                    _check_retained_source(source, stage_only=not os.path.lexists(source['source']))
                return True
            return (all(not os.path.lexists(source['stage']) for source in row['sources'])
                    and any(row in transaction.get('albums', [])
                            and (all(s in transaction['sources'] for s in row['sources'])
                                 if (manifest.get('provenance') or {}).get('kind') == 'organized_album'
                                 else transaction['sources'] == row['sources'])
                            for transaction in state['completed'].values()))
        return expected_fingerprint is None and _legacy_album_finalized(service, issue, state)
    except FINALIZATION_ERRORS:
        return False


def _recover_verified_albums(service, albums, records):
    """Reconstruct receipt-owned work from staging, without ingestion or providers."""
    import mixie_staging
    organized = mixie_staging.records()
    result = dict(albums)
    existing = [set(service._album_issue(album)['tracks']) for album in albums.values()]
    for fingerprint, entry in records.items():
        if not isinstance(entry, dict):
            continue
        manifest = entry.get('source_manifest')
        if not isinstance(manifest, dict) or not sort._is_sha256(fingerprint):
            continue
        name, tracks = manifest.get('import_name'), entry.get('tracks')
        try:
            if not sort._safe_name(name):
                continue
            _claimed_audio(name, tracks, manifest['payload_hashes'])
            # A later purchase may reuse the same public Artist - Album folder.
            # Only recover a receipt for this exact set of source transactions.
            proof = manifest.get('provenance') or {}
            if (name in organized or proof.get('kind') == mixie_staging.KIND) and organized.get(name) != proof:
                continue
            if not (Path(sort.staging_folder) / name).is_dir() or any(set(tracks) & paths for paths in existing):
                continue
            key = (name, 'verified-recovery:' + fingerprint)
            result[key] = {'album': entry['album'],
                           'tracks': [{'path': Path(sort.staging_folder) / relative} for relative in tracks]}
            existing.append(set(tracks))
        except FINALIZATION_ERRORS:
            continue
    return result


def _cleanup_id(sources, rows):
    return hashlib.sha256(json.dumps({'sources': sources, 'albums': rows},
                    sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _cleanup_sources(sources, rows, *, allow_source_cleanup, loose_files=False, require_stage_only=False):
    if not allow_source_cleanup:
        return
    sources = sorted(sources, key=lambda source: (source['source_name'], source['name']))
    state = _state()
    if state['active'] is not None:
        raise RuntimeError('Previous cleanup transaction has not recovered.')
    identity = _cleanup_id(sources, rows)
    transaction = {'id': identity, 'phase': 'prepared', 'sources': sources, 'albums': rows}
    if loose_files:
        transaction['scope'] = 'loose_files'
    stage_only = {s['name'] for s in sources if not os.path.lexists(s['source'])}
    if require_stage_only and len(stage_only) != len(sources):
        raise RuntimeError('Inbox delivery appeared. Keep both copies and preview again.')
    stage_only.update(name for row in rows for name, ref in row['originals'].get('deliveries', {}).items()
                      if ref.get('unavailable') == 'inbox_absent')
    if stage_only:
        transaction['stage_only'] = sorted(stage_only)
    _check_cleanup_claims(transaction)
    _validate_archives(transaction, prepare_revisions=not loose_files)
    for source in sources:
        _check_retained_source(source, stage_only=source['name'] in stage_only)
    state['active'] = transaction
    _write(state)  # Durable journal BEFORE ANY source or staging rename.
    _resume_transaction(state, allow_source_cleanup=True)


def _finish_shared_source(service, keys, albums, records, *, allow_source_cleanup, batch=None, progress=None):
    issues = [service._album_issue(albums[key]) for key in keys]
    name = issues[0]['import_name']
    if any(issue['import_name'] != name for issue in issues):
        raise RuntimeError('Shared source has inconsistent import identities.')
    union = [relative for issue in issues for relative in issue['tracks']]
    if len(set(union)) != len(union):
        raise RuntimeError('Two albums claim the same source track.')
    verified, errors = [], []
    for issue in issues:
        try:
            verified.append(_verified_entry(service, issue, records))
        except FINALIZATION_ERRORS as error:
            verified.append(None)
            errors.append(f"{issue['album']}: {error}")
    if not any(verified):
        return 0, errors
    source = _complete_source(name, union, allow_partial=True)
    outputs = [_relative_output(pair[1]) for pair in verified if pair is not None]
    output_roots = [root for _, _, root in outputs]
    if len(set(output_roots)) != len(output_roots):
        raise RuntimeError('Two album imports share one library destination.')
    audio = {relative for relative in source['stage_hashes']
             if Path(relative).suffix.casefold() in constants.music_file_types}
    claimed = _claimed_audio(name, union, source['stage_hashes'])
    delivery_artist = 'Various Artists'
    if all(verified) and claimed == audio:
        artists = {artist for artist, _, _ in outputs}
        delivery_artist = next(iter(artists)) if len(artists) == 1 else 'Various Artists'
    rows, count = [], 0
    for position, (issue, pair) in enumerate(zip(issues, verified), 1):
        if pair is None:
            continue
        if progress is not None:
            progress(f"    Verifying album {position}/{len(issues)}: {issue['album']}")
        try:
            fingerprint, entry = pair
            row, created = _archive_album(service, issue, fingerprint, entry, [source],
                                          {name: sorted(issue['tracks'])}, batch=batch, delivery_artist=delivery_artist)
            rows.append(row)
            count += int(created)
        except FINALIZATION_ERRORS as error:
            errors.append(f"{issue['album']}: {error}")
    selected_verified = len(rows) == len(issues)
    if allow_source_cleanup and selected_verified and claimed != audio:
        # Review applies one album at a time. A sibling already archived in
        # this exact delivery no longer has a review row to select.
        selected = {row['fingerprint'] for row in rows}
        for fingerprint, sibling in _state()['finalized'].items():
            if (fingerprint in selected or sibling['import_name'] != name
                    or sibling['sources'] != [source] or sibling['source_claims'] != {name: sibling['tracks']}):
                continue
            own = _claimed_audio(name, sibling['tracks'], source['stage_hashes'])
            if claimed & own:
                raise RuntimeError('Two album receipts overlap within this delivery. Source retained.')
            prior = {'import_name': name, 'tracks': sibling['tracks'], 'album': sibling['import_receipt']['album']}
            if _verified_entry(service, prior, records) != (fingerprint, sibling['import_receipt']):
                raise RuntimeError('Previously archived sibling no longer matches its verified import.')
            folder = _relative_output(sibling['import_receipt'])[2]
            if folder in output_roots:
                raise RuntimeError('Two album imports share one library destination.')
            output_roots.append(folder)
            claimed.update(own)
            rows.append(sibling)
    if claimed != audio:
        errors.append(f'{name}: {SHARED_UNCLAIMED}')
    elif not selected_verified:
        errors.append(f'{name}: {SHARED_UNRESOLVED}')
    else:
        try:
            _cleanup_sources([source], rows, allow_source_cleanup=allow_source_cleanup)
        except FINALIZATION_ERRORS as error:
            errors.append(f'{name}: {error}')
            # Archive receipts remain durable, but do not report a failed cleanup
            # transaction as newly successful to legacy callers.
            return 0, errors
    return count, errors


def finish_verified_albums(service, albums, index=None, *, allow_source_cleanup=False, progress=None,
                           selected_only=False):
    """Archive verified albums independently; physical cleanup is opt-in.

    Return (newly finalized album groups, deferred archive/cleanup explanations).
    A finalized group can intentionally retain its complete shared physical source.
    Repeated calls validate durable per-album receipts without recreating archives.
    Existing .verified_imports entries can recover work even when albums is empty.
    All callers must hold the existing ingest_session lock.
    """
    resume_cleanup(allow_source_cleanup=allow_source_cleanup)
    if _state()['active'] is not None:
        return 0, ['Protected cleanup is pending; explicit allow_source_cleanup=True is required to resume.']
    records = service._verified_imports()
    if not records:
        return 0, []
    if not selected_only:
        albums = _recover_verified_albums(service, albums, records)
    if not albums and selected_only:
        return 0, []
    successes, errors = 0, []
    batch = _SharedOriginalBatchProof()
    import mixie_staging
    plans = mixie_staging.records()
    organized = {name: p for name, p in plans.items() if not p.get("direct")}
    if organized:
        import ingest.finalize_staging as mixie_staging_finalize
        successes, errors = mixie_staging_finalize.finish(service, albums, records, organized,
                                                           batch, allow_source_cleanup, progress,
                                                           selected_only=selected_only)
        if _state()['active'] is not None:
            return successes, errors
        albums = {key: album for key, album in albums.items() if key[0] not in organized}
    by_import = defaultdict(list)
    for key in albums:
        by_import[service._album_issue(albums[key])['import_name']].append(key)
    # Preserve the existing exact-duplicate group policy for independent whole
    # deliveries. Shared physical deliveries require their own per-album receipts,
    # never a representative's receipt for an unresolved sibling.
    duplicate_groups = [members for members in _group_members(albums, index)
                        if len(members) > 1 and all(len(by_import[key[0]]) == 1 for key in members)]
    duplicate_keys = {key for members in duplicate_groups for key in members}
    pending_sources = [(name, keys) for name, keys in sorted(by_import.items())
                       if not any(key in duplicate_keys for key in keys)]
    for position, (import_name, keys) in enumerate(pending_sources, 1):
        if progress is not None:
            progress(f"Delivery {position}/{len(pending_sources)}: {import_name}")
        try:
            count, problems = _finish_shared_source(service, keys, albums, records,
                                                    allow_source_cleanup=allow_source_cleanup,
                                                    batch=batch, progress=progress)
            successes += count
            errors.extend(problems)
        except FINALIZATION_ERRORS as error:
            errors.append(f'{import_name}: {error}')
        if _state()['active'] is not None:
            return successes, errors
    for members in duplicate_groups:
        try:
            selected = None
            for key in members:
                issue = service._album_issue(albums[key])
                pair = _verified_entry(service, issue, records)
                if pair is not None:
                    selected = issue, pair
                    break
            if selected is None:
                continue
            issue, (fingerprint, entry) = selected
            sources, claims = [], {}
            for key in members:
                member_issue = service._album_issue(albums[key])
                name = member_issue['import_name']
                sources.append(_complete_source(name, member_issue['tracks']))
                claims[name] = sorted(member_issue['tracks'])
                if index is not None and index.source(key) is not None:
                    index.validated_mapping(key)
            row, created = _archive_album(service, issue, fingerprint, entry, sources, claims, batch=batch)
            _cleanup_sources(sources, [row], allow_source_cleanup=allow_source_cleanup)
            successes += int(created)
        except FINALIZATION_ERRORS as error:
            errors.append(f'{albums[members[0]]["album"]}: {error}')
            if _state()['active'] is not None:
                break
    if plans and allow_source_cleanup:
        import ingest.finalize_staging as mixie_staging_finalize
        direct = {k:p for k,p in plans.items() if not selected_only or k in by_import or p.get('direct') in by_import}
        mixie_staging_finalize.retire_direct(direct)
    if allow_source_cleanup and sort.clean_album_layout() and _state()['active'] is None:
        mixie_staging.update_browser()
    return successes, errors
