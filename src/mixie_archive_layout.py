"""Versioned artist ZIP storage, read-only audits and reversible activation.

The layout marker is the commit point. The old ledger, journals and CAS tree
are retained byte for byte for rollback. Unknown files are never moved.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import ctypes
import sys

import sort

MARKER = 'layout.json'
PENDING = 'migration-pending.json'
LEDGER = '.mixie-finalization.json'
RECOVERY_DIRS = ('.mixie-finalization-quarantine', '.cleanup-quarantine', '.housekeeping-trash')


class PendingLegacyPurchase(ValueError):
    """A known purchase has unfinished v1 archive work that can be retried from receipts."""


def state(backup):
    return Path(backup).parent / '.mixie_state' / 'archive-v2'


def directory(path, *, create=False):
    import mixie_shared_originals as store
    return store._directory(Path(path), create=create, missing_ok=not create)


def regular(path):
    import mixie_shared_originals as store
    return store._regular(Path(path))


def read(path):
    regular(path)
    return json.loads(path.read_bytes())


def active(backup):
    root = directory(state(backup))
    marker = root / MARKER
    if not os.path.lexists(marker):
        return None
    data = read(marker)
    if not isinstance(data, dict) or data.get('version') != 2 or not isinstance(data.get('legacy'), dict):
        raise ValueError('Invalid archive layout marker.')
    return data


def ops(backup, kind, *, create=False):
    root = state(backup) if active(backup) else Path(backup)
    return directory(root / kind, create=create)


def ledger(backup):
    return (state(backup) if active(backup) else Path(backup)) / LEDGER


def relative_zip(artist, name, ident):
    if not sort._is_sha256(ident):
        raise ValueError('Invalid delivery identity.')
    base = Path(name).stem if name.casefold().endswith('.zip') else name
    return Path('Originals', sort.safe_path_part(artist), f'{sort.safe_path_part(base)}--{ident[:16]}.zip')


def visible(backup, relative, ident):
    p = Path(relative)
    if (p.is_absolute() or len(p.parts) != 3 or p.parts[0] != 'Originals'
            or not p.name.endswith('--' + ident[:16] + '.zip') or
            any(not sort._safe_name(part) for part in p.parts)):
        raise ValueError('Invalid artist archive location.')
    target = Path(backup) / p
    directory(target.parent)
    return target


def delivery_artist(source):
    import tag
    credits = set()
    for name in source['stage_hashes']:
        if Path(name).suffix.lower() not in tag.constants.music_file_types:
            continue
        try:
            row = tag.read_track_metadata(Path(source['stage']) / name)
        except (tag.MutagenError, OSError, ValueError):
            return 'Various Artists'
        values = (row or {}).get('album_artist') or (row or {}).get('artist') or ()
        if len(values) != 1 or not values[0].strip():
            return 'Various Artists'
        credits.add(values[0].strip())
    return next(iter(credits)) if len(credits) == 1 else 'Various Artists'


def _files(folder):
    directory(folder)
    if not folder.exists():
        return
    for parent, dirs, names in os.walk(folder, followlinks=False, onerror=_raise):
        for name in dirs:
            directory(Path(parent) / name)
        for name in names:
            p = Path(parent) / name
            regular(p)
            yield p


def _raise(error):
    raise error


def _sha(path):
    regular(path)
    return sort.file_checksum(path).hex()

def rename_noreplace(src, dest):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(-100, os.fsencode(src), -100, os.fsencode(dest), 1) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), dest)


def _confirmed_copy(src, dest, expected, scratch):
    if _sha(src) != expected:
        raise ValueError(f'Source checksum changed: {src}')
    if os.path.lexists(dest):
        if _sha(dest) != expected:
            raise ValueError(f'Conflicting destination: {dest}')
        return
    directory(dest.parent, create=True)
    directory(scratch, create=True)
    tmp = scratch/(expected+'.copy-partial')
    if os.path.lexists(tmp):
        regular(tmp)
        flags = os.O_RDWR
    else:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
    fd = os.open(tmp, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd,'r+b') as handle, src.open('rb') as original:
        if not os.path.samestat(os.fstat(handle.fileno()), regular(tmp)):
            raise ValueError(f'Archive migration partial changed: {tmp}')
        for chunk in iter(lambda:handle.read(1024*1024), b''):
            if chunk != original.read(len(chunk)):
                raise ValueError(f'Archive migration partial differs from the original: {tmp}')
        shutil.copyfileobj(original, handle, 1024*1024)
        handle.flush()
        os.fsync(handle.fileno())
    if _sha(tmp) != expected or _sha(src) != expected:
        raise ValueError('Migration copy did not verify.')
    rename_noreplace(tmp, dest)
    sort._sync_directory(dest.parent)
    sort._sync_directory(scratch)


def _copy_bytes(jobs, scratch):
    total = 0
    for src, dest, digest in jobs:
        if not os.path.lexists(dest):
            partial = scratch/(digest+'.copy-partial')
            written = regular(partial).st_size if os.path.lexists(partial) else 0
            total += max(0, src.stat().st_size - written)
    return total


def visible_tree(backup, *, recovering=False):
    """Count artist ZIPs and identify every misplaced entry without opening music."""
    backup = directory(Path(backup))
    counts = {'Library': 0, 'Originals': 0}
    other, directories = [], []
    for parent, dirs, files in os.walk(backup, onerror=_raise) if backup.exists() else ():
        for name in dirs:
            rel = directory(Path(parent) / name).relative_to(backup)
            if rel.parts[0] not in counts or len(rel.parts) > 2:
                directories.append(str(rel))
        for name in files:
            path = Path(parent) / name
            rel = path.relative_to(backup)
            if recovering and rel.parts[0] == 'Originals' and len(rel.parts) == 3 and path.lstat().st_nlink == 2:
                # The no-clobber ZIP publisher briefly links its sealed partial and
                # its destination. Only the corresponding journal can explain it.
                import mixie_shared_originals as store
                prefix = path.stem.rsplit('--', 1)[-1]
                if len(prefix) != 16 or any(c not in '0123456789abcdef' for c in prefix):
                    raise ValueError(f'Unexplained archive link: {path}')
                matches = list((state(backup)/'deliveries').glob(prefix+'*.partial'))
                if len(matches) != 1:
                    raise ValueError(f'Unexplained archive link: {path}')
                partial = matches[0]
                intent = read(partial.with_suffix('.json'))
                if (intent.get('object_id') != partial.stem
                        or (intent.get('archive') or {}).get('path') != str(path)):
                    raise ValueError(f'Unbound archive publication: {path}')
                store._regular(path, peer=partial)
            else:
                regular(path)
            if len(rel.parts) == 3 and rel.parts[0] in counts and path.suffix == '.zip':
                counts[rel.parts[0]] += 1
            else:
                other.append(str(rel))
    return {'visible_zips': counts, 'nonconforming_files': sorted(other),
            'unexpected_directories': sorted(directories)}


def _archive_audit(backup, *, deep):
    import mixie_finalizer as final
    import mixie_shared_originals as store
    report = visible_tree(backup)
    document = read(ledger(backup)) if os.path.lexists(ledger(backup)) else {}
    if document and (document.get('version') != 1 or not isinstance(document.get('completed'), dict)
                     or not isinstance(document.get('finalized', {}), dict)):
        raise ValueError('Unknown finalization journal schema.')
    if document.get('active') is not None:
        raise ValueError('An earlier source cleanup is unfinished. To authorize resuming its verified transaction, '
                         'use mixie.py --finalize-verified --allow-source-cleanup before archive repair.')
    source_info, pins, verified_rows = {}, set(), {}
    batch = final._SharedOriginalBatchProof() if deep else None
    rows = list(document.get('finalized', {}).values())
    for txn in document.get('completed', {}).values():
        rows.extend(txn.get('albums') or [txn])
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid archive receipt.')
        identity = row.get('fingerprint')
        if identity and verified_rows.get(identity) == row:
            continue  # The same immutable row is also embedded in the completed cleanup journal.
        if deep:
            final._validate_archives(row, batch=batch)
        if identity:
            verified_rows[identity] = row
        lib = row.get('library',{})
        for record in (lib, row.get('originals',{})):
            if 'path' in record and (record.get('scope') != 'library_snapshot' or Path(record['path']).is_relative_to(backup)):
                pins.add(str(Path(record['path']).relative_to(backup)))
        for src in row.get('sources', []):
            ident = hashlib.sha256(store._json(store.delivery_descriptor(src))).hexdigest()
            ref = (row.get('originals') or {}).get('deliveries',{}).get(src['name'],{}).get('archive')
            if not ref:
                continue
            if deep:
                batch.validate(src, ref)
            physical = store.archive_path(backup, src, ref)
            pins.add(str(physical.relative_to(backup)))
            entry = source_info.setdefault(ident, {'names':set(), 'artists':set(), 'covered':set(), 'payload':set()})
            entry['names'].add(src['source_name'])
            entry['artists'].add(Path(row['library_root']).parent.name if lib.get('scope') == 'library_snapshot' else Path(lib['path']).parent.name)
            entry['covered'].update(row['originals']['deliveries'][src['name']]['claimed_audio_sha256'])
            entry['payload'].update(n for n in src['stage_hashes'] if Path(n).suffix.lower() in store.constants.music_file_types)
    checked, unbound, unbound_journals = 0, [], []
    if deep:
        for p in _files(backup):
            if p.suffix.lower() != '.zip':
                continue
            checked += 1
            name = str(p.relative_to(backup))
            if name not in pins:
                sort.zip_manifest(p)
                unbound.append(name)
        marker = active(backup)
        if marker:
            published = set()
            for p in _files(state(backup)/'deliveries'):
                if p.suffix != '.json' or p.stem not in source_info:
                    unbound_journals.append(p.name)
                else:
                    published.add(p.stem)  # batch.validate already verified this exact journal
            unbound_journals.extend(sorted((set(marker['legacy']) | set(source_info)) - published))
    return {**report, 'zip_inventories_read': checked, 'unbound_zips': sorted(unbound),
            'unbound_journals': sorted(set(unbound_journals)), 'receipt_rows': len(rows)}, source_info


def audit(backup, deep=False):
    return _archive_audit(Path(backup), deep=deep)[0]


def _require_clean(backup, report):
    for name in ('Originals', 'Library'):
        if not directory(backup/name).is_dir():
            raise ValueError(f'Missing archive directory: {backup/name}')
    for field, description in (('nonconforming_files', 'files outside artist ZIP folders'),
                               ('unexpected_directories', 'unexpected directories'),
                               ('unbound_zips', 'ZIPs without a verified receipt'),
                               ('unbound_journals', 'purchase records without a verified album archive')):
        entries = report.get(field, ())
        if entries:
            examples = ', '.join(entries[:3])
            raise ValueError(f'{len(entries)} {description} in {backup}: {examples}. '
                             'These entries remain in place for inspection.')


def prepare_store(backup, *, mirror=None):
    """Called under the ingest lock. Migrate once, then check layout without rereading music."""
    import mixie_legacy_snapshots as snapshots
    backup = Path(backup)
    root = state(backup)
    marker = active(backup)
    changed = False
    if not marker or os.path.lexists(root/PENDING):
        print('Preparing artist ZIP folders and verifying existing purchase receipts...', flush=True)
        activate(backup)
        marker = active(backup)
        changed = True
    regular(root/LEDGER)
    legacy_paths = [backup/LEDGER, backup/'Originals'/'Shared'/'sha256',
                    backup/'Originals'/'Shared'/'deliveries']
    legacy_paths.extend(backup/name for name in marker.get('empty_recovery_dirs', ())
                        if name in RECOVERY_DIRS)
    if any(os.path.lexists(path) for path in legacy_paths):
        print('Preserving the previous archive paths for rollback...', flush=True)
        retire(backup)
        changed = True
    phase = snapshots.phase(backup)
    if phase == 'restoring':
        raise ValueError('Resume the interrupted unshelve before repairing the archive.')
    if phase == 'shelving' or any(snapshots._kind(p.name, preserve_other=mirror is not None) for p in backup.iterdir()):
        print('Checking loose backup contents against independent copies...', flush=True)
        snapshots.relocate(backup, mirror, archived=mirror is None, preserve_other=mirror is not None)
        changed = True
    report = audit(backup, deep=True) if changed else visible_tree(backup, recovering=True)
    _require_clean(backup, report)
    return report


def proposal(backup, *, deep=False):
    import mixie_shared_originals as store
    backup = Path(backup)
    if active(backup):
        raise ValueError('Archive layout v2 is already active.')
    report, sources = _archive_audit(backup, deep=deep)
    legacy = backup/'Originals'/'Shared'
    journals = legacy/'deliveries'
    objects = {}
    jobs = []
    for p in _files(journals):
        ident = p.name.split('.')[0]
        if sort._is_sha256(ident) and p.name in (ident+'.partial', ident+'.json.tmp'):
            if os.path.lexists(journals/(ident+'.json')) or os.path.lexists(journals/(ident+'.json.tmp')):
                raise PendingLegacyPurchase(f'Incomplete purchase publication: {p.name}')
        if not p.name.endswith('.json'):
            raise ValueError(f'Unrecognized shared purchase file: {p}')
        row = read(p)
        ident, desc = row.get('object_id'), row.get('descriptor')
        if (not isinstance(desc, dict) or hashlib.sha256(store._json(desc)).hexdigest() != ident
                or p.name != ident+'.json' or row.get('state') not in ('building','sealed','published')):
            raise ValueError(f'Unfinished or unrecognized shared journal: {p}')
        if row['state'] != 'published':
            raise PendingLegacyPurchase(f'Unfinished purchase journal: {p.name}')
        parsed = store._read_journal(p, legacy, ident, desc)
        rec = parsed['archive']
        blob = store._check_record(legacy, ident, desc, rec)
        regular(blob)
        if deep:
            store._verify(blob, desc, rec['file_sha256'])
        # Unbound objects lack delivery name/artist ownership, so retain
        # the legacy bytes and require recovery before a store cutover.
        src = sources.get(ident)
        if not src:
            raise PendingLegacyPurchase(f'Delivery journal lacks an independently pinned album receipt: {ident}')
        artist = (next(iter(src['artists'])) if len(src['artists']) == 1
                  and src['covered'] == src['payload'] else 'Various Artists')
        rel = str(relative_zip(artist, sorted(src['names'])[0], ident))
        objects[ident] = {'path':rel, 'sha256':rec['file_sha256']}
        jobs.append((blob, backup/rel, rec['file_sha256']))
        jobs.append((p, state(backup)/'deliveries'/p.name, _sha(p)))
    if set(sources) != set(objects):
        raise ValueError('Finalized receipt refers to a missing delivery journal.')
    # Shared can also be a real artist. A copy published before a power loss
    # is acceptable here only when it exactly matches this migration's job.
    projected = {dest for _,dest,h in jobs if dest.parent == legacy and dest.exists() and _sha(dest) == h}
    found = set(_files(legacy)) - projected
    if found != {src for src, _, _ in jobs}:
        raise ValueError('Unaccounted file in the legacy shared store; retain it for recovery.')
    old_ledger = backup/LEDGER
    if old_ledger.exists():
        jobs.append((old_ledger,state(backup)/LEDGER,_sha(old_ledger)))
    old_hashes = {str(src.relative_to(backup)):h for src,_,h in jobs}
    empty_dirs = []
    for name in RECOVERY_DIRS:
        hold = directory(backup/name)
        if hold.exists():
            if any(hold.iterdir()):
                raise ValueError(f'Unfinished cleanup recovery remains in {hold}. '
                                 'Resolve the protected transaction before archive migration.')
            empty_dirs.append(name)
    return report, {'version':2,'legacy':objects,'original_files':old_hashes,'empty_recovery_dirs':empty_dirs}, jobs


def activate(backup):
    backup = Path(backup)
    root = state(backup)
    if active(backup):
        if os.path.lexists(root/PENDING):
            if read(root/PENDING) != active(backup):
                raise ValueError('Pending and active layout receipts disagree.')
            audit(backup,deep=True)
            (root/PENDING).unlink()
            sort._sync_directory(root)
        return
    _, marker, jobs = proposal(backup)
    required = _copy_bytes(jobs,root/'work')
    available = shutil.disk_usage(backup if backup.exists() else backup.parent).free
    if required + 1024*1024 > available:
        raise ValueError(f'Migration needs {required:,} copy bytes plus working space. Available: {available:,}.')
    if jobs:
        print(f"Verifying {len(marker['legacy'])} original deliveries before migration. "
              f"Remaining copy size: {required:,} bytes.", file=sys.stderr, flush=True)
    audit(backup,deep=True)
    directory(root,create=True)
    pending = root/PENDING
    if pending.exists() and read(pending) != marker:
        raise ValueError('Source changed since migration began. Preserve both copies for recovery.')
    sort._atomic_json(pending,marker)
    for src,dest,digest in jobs:
        if dest.is_relative_to(backup) and dest.suffix == '.zip':
            print(f'Checking Originals ZIP: {dest.relative_to(backup)}', file=sys.stderr, flush=True)
        _confirmed_copy(src,dest,digest,root/'work')
    if not (backup/LEDGER).exists():
        initial = {'version':1,'active':None,'completed':{},'finalized':{}}
        if (root/LEDGER).exists() and read(root/LEDGER) != initial:
            raise ValueError('Unexpected preexisting v2 finalization journal.')
        sort._atomic_json(root/LEDGER,initial)
    directory(backup/'Originals',create=True)
    directory(backup/'Library',create=True)
    sort._atomic_json(root/MARKER,marker)
    audit(backup,deep=True)
    pending.unlink()
    sort._sync_directory(root)


def _old_locations(marker):
    shared = 'Originals/Shared'
    if any(Path(row['path']).parent == Path(shared) for row in marker['legacy'].values()):
        return (shared+'/sha256', shared+'/deliveries', LEDGER)
    return (shared, LEDGER)


def retire(backup):
    """Retain the entire v1 shared tree and ledger for rollback, including on retry."""
    backup = Path(backup)
    root = state(backup)
    marker = active(backup)
    if not marker or os.path.lexists(root/PENDING):
        raise ValueError('Finish and verify archive activation first.')
    audit(backup,deep=True)
    saved = directory(root/'v1-rollback',create=True)
    # Absolute references in other legacy consumers must be dealt with on
    # their own terms. Do not retire an externally pinned location.
    for p in backup.parent.glob('.*.json'):
        regular(p)
        with p.open('rb') as f:
            tail = b''
            for chunk in iter(lambda:f.read(1024*1024),b''):
                data = tail+chunk
                if b'Originals/Shared/' in data or LEDGER.encode() in data:
                    raise ValueError(f'External state still references the v1 location: {p.name}')
                tail = data[-256:]
    empty = marker.get('empty_recovery_dirs',[])
    if not isinstance(empty,list) or any(n not in RECOVERY_DIRS for n in empty):
        raise ValueError('Invalid recovery directory receipt.')
    for rel in (*_old_locations(marker), *empty):
        src, dest = backup/rel, saved/rel
        if os.path.lexists(src) and os.path.lexists(dest):
            raise ValueError('Legacy rollback destination is occupied.')
        location = dest if os.path.lexists(dest) else src
        if rel in empty and (not directory(location).exists() or any(location.iterdir())):
            raise ValueError(f'Legacy recovery directory is no longer empty: {rel}')
        prefix = rel+'/'
        expected = {k:v for k,v in marker['original_files'].items() if k==rel or k.startswith(prefix)}
        if location.is_dir():
            found = {str(Path(rel)/p.relative_to(location)):_sha(p) for p in _files(location)}
        elif os.path.lexists(location):
            found = {rel:_sha(location)}
        else:
            found = {}
        if expected != found:
            raise ValueError(f'Legacy bytes no longer match the migration receipt: {rel}')
        if location == src and os.path.lexists(src):
            directory(dest.parent,create=True)
            rename_noreplace(src,dest)
            sort._sync_directory(src.parent)
            sort._sync_directory(dest.parent)


def rollback(backup):
    """Restore v1 paths only while the activated ledger and pins are unchanged."""
    backup = Path(backup)
    import mixie_legacy_snapshots as snapshots
    if snapshots.phase(backup) not in (None, 'restored'):
        raise ValueError('Restore preserved loose backup paths with unshelve before archive rollback.')
    root = state(backup)
    marker = active(backup)
    if marker is None:
        pending = root/PENDING
        if not os.path.lexists(pending):
            return
        # Before activation the old store was never withdrawn; verify its
        # original files before releasing the normal writer.
        marker = read(pending)
        for rel, digest in marker['original_files'].items():
            if _sha(backup/rel) != digest:
                raise ValueError('The original v1 state changed during migration.')
        pending.unlink()
        sort._sync_directory(root)
        return
    if os.path.lexists(root/PENDING) and read(root/PENDING) != marker:
        raise ValueError('Migration and rollback records disagree.')
    pins = marker['original_files']
    if LEDGER in pins:
        if _sha(root/LEDGER) != pins[LEDGER]:
            raise ValueError('Archive state advanced; keep v2 and its recovery history.')
    elif read(root/LEDGER) != {'version':1,'active':None,'completed':{},'finalized':{}}:
        raise ValueError('A new archive transaction exists; keep v2 active.')
    expected = {Path(k).name:d for k,d in pins.items() if k.startswith('Originals/Shared/deliveries/')}
    if {p.name:_sha(p) for p in _files(root/'deliveries')} != expected:
        raise ValueError('The v2 delivery journals have advanced.')
    for rel,digest in pins.items():
        old = backup/rel
        held = root/'v1-rollback'/rel
        if _sha(held if os.path.lexists(held) else old) != digest:
            raise ValueError('The v1 rollback bytes changed.')
    empty = marker.get('empty_recovery_dirs',[])
    if not isinstance(empty,list) or any(n not in RECOVERY_DIRS for n in empty):
        raise ValueError('Invalid recovery directory receipt.')
    for rel in empty:
        old,held = backup/rel,root/'v1-rollback'/rel
        point = held if os.path.lexists(held) else old
        if not directory(point).exists() or any(point.iterdir()):
            raise ValueError(f'Legacy recovery directory changed: {rel}')
    sort._atomic_json(root/PENDING,marker)
    for rel in (*_old_locations(marker), *empty):
        old,held = backup/rel,root/'v1-rollback'/rel
        if os.path.lexists(held):
            if os.path.lexists(old):
                raise ValueError('Original rollback location is occupied.')
            directory(old.parent,create=True)
            rename_noreplace(held,old)
            sort._sync_directory(old.parent)
            sort._sync_directory(held.parent)
    (root/MARKER).unlink()
    sort._sync_directory(root)
    (root/PENDING).unlink()
    sort._sync_directory(root)
    # Canonical ZIP copies and the v2 journal remain available for inspection.


def main(argv=None):
    import archive
    import mixie
    import mixie_legacy_snapshots as snapshots
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['audit','verify','plan','activate','retire','rollback',
                                               'shelf-plan','shelve','unshelve'])
    parser.add_argument('--confirm')
    parser.add_argument('--backup-copy',type=Path,help='Independent mirror of .backups for loose snapshot relocation.')
    args=parser.parse_args(argv)
    backup = Path(archive.backup_folder)
    if args.operation in ('audit','verify'):
        result = audit(backup,deep=args.operation=='verify')
    elif args.operation=='shelf-plan':
        result = snapshots.plan(backup,args.backup_copy)
    elif args.operation=='plan':
        if active(backup):
            result = {'layout':'active', **audit(backup)}
        else:
            report, marker, jobs = proposal(backup)
            result = {**report, 'delivery_paths':marker['legacy'],
                      'copy_bytes':_copy_bytes(jobs,state(backup)/'work'),
                      'free_bytes':shutil.disk_usage(backup if backup.exists() else backup.parent).free,
                      'retained_v1_files':len(jobs)}
    else:
        if args.confirm != args.operation.upper():
            parser.error('Explicit confirmation required: --confirm '+args.operation.upper())
        if not mixie._import_first_enabled():
            raise ValueError('Artist ZIP layout requires the verified-library-first workflow.')
        with mixie.ingest_session(archive_maintenance=True):
            if args.operation in ('shelve','unshelve'):
                snapshots.relocate(backup,args.backup_copy,restore=args.operation=='unshelve')
            else:
                if snapshots.phase(backup) in ('shelving','restoring'):
                    raise ValueError('Resume the pending loose backup relocation first.')
                {'activate':activate,'retire':retire,'rollback':rollback}[args.operation](backup)
        result = {'layout':'v2' if active(backup) else 'v1',**audit(backup)}
    print(json.dumps(result,indent=2,ensure_ascii=False))


if __name__=='__main__':
    main()
