"""Preserve old loose backups by verified relocation on the same filesystem."""
import hashlib
import json
import os
from pathlib import Path
import re

import mixie_archive_layout as layout
import sort

RECORD = 'loose-backup-relocation.json'
SNAPSHOT = re.compile(r'[0-9a-f]{12}-[0-9a-f]{20}')
TEMPORARY = re.compile(r'\.mixie-zip-[a-zA-Z0-9_-]+\.tmp')


def _kind(name, *, preserve_other=False):
    if SNAPSHOT.fullmatch(name):
        return 'staged_snapshot'
    if TEMPORARY.fullmatch(name):
        return 'interrupted_zip'
    if (preserve_other and sort._safe_name(name) and not name.startswith('.')
            and name not in ('Originals', 'Library', 'Recovery')):
        return 'historical_entry'
    return None


def _record(backup):
    path = layout.state(backup)/RECORD
    if not os.path.lexists(path):
        return None
    record = layout.read(path)
    if (not isinstance(record, dict) or record.get('version') != 1
            or record.get('phase') not in ('shelving','shelved','restoring','restored')
            or not isinstance(record.get('items'),dict)):
        raise ValueError('Invalid legacy relocation receipt.')
    for name, expected in record['items'].items():
        if (not _kind(name, preserve_other=True) or not isinstance(expected,dict)
                or _kind(name, preserve_other=True) != expected.get('kind')
                or not sort._is_sha256(expected.get('sha256'))):
            raise ValueError('Invalid legacy relocation inventory.')
    return record


def phase(backup):
    return (_record(backup) or {}).get('phase')


def _evidence(path):
    kind = _kind(path.name, preserve_other=True)
    if kind == 'interrupted_zip':
        return {'kind':kind,'files':1,'bytes':layout.regular(path).st_size,'sha256':layout._sha(path)}
    if kind == 'historical_entry':
        if not path.is_dir():
            return {'kind':kind,'files':1,'bytes':layout.regular(path).st_size,'sha256':layout._sha(path)}
        layout.directory(path)
        tree = sorted(layout._files(path))
        dirs = sorted(str((Path(parent)/d).relative_to(path)) for parent, names, _ in os.walk(path) for d in names)
        hashes = {str(p.relative_to(path)):layout._sha(p) for p in tree}
        payload = json.dumps({'dirs':dirs, 'files':hashes}, sort_keys=True).encode()
        return {'kind':kind,'files':len(tree),'bytes':sum(p.stat().st_size for p in tree),
                'sha256':hashlib.sha256(payload).hexdigest()}
    if kind != 'staged_snapshot':
        raise ValueError('Unrecognized legacy backup item.')
    layout.directory(path)
    if {p.name for p in path.iterdir()} != {'manifest.json','original'}:
        raise ValueError(f'Unexpected files in a staged snapshot: {path}')
    meta = layout.read(path/'manifest.json')
    if not isinstance(meta,dict) or not sort._safe_name(meta.get('import_name')):
        raise ValueError(f'Unexpected legacy staged manifest: {path}')
    owner = hashlib.sha256(meta['import_name'].encode()).hexdigest()[:12]
    snap = hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()[:20]
    if path.name != owner+'-'+snap:
        raise ValueError(f'Legacy snapshot ID does not match its manifest: {path}')
    actual = sort.file_manifest(path/'original')
    if not actual or actual != meta.get('files'):
        raise ValueError(f'Legacy snapshot member checksum mismatch: {path}')
    hashes = {'manifest.json':layout._sha(path/'manifest.json'),
              **{'original/'+p:h for p,h in actual.items()}}
    tree = list(layout._files(path))
    if {str(p.relative_to(path)) for p in tree} != set(hashes):
        raise ValueError(f'Unexpected legacy snapshot member: {path}')
    digest = hashlib.sha256(json.dumps(hashes,sort_keys=True).encode()).hexdigest()
    return {'kind':kind,'files':len(tree),'bytes':sum(p.stat().st_size for p in tree),'sha256':digest}


def _verify_references(backup, names):
    if not names:
        return
    keys = {encoded for n in names for encoded in (n.encode(), json.dumps(n,ensure_ascii=True)[1:-1].encode())}
    overlap = max(map(len,keys))
    # Include active and historical top-level consumers and both generations
    # of archive receipts. A conservative name match keeps the old path.
    docs = set(backup.parent.glob('.*.json'))
    provenance = sort.staging_db.root(base=backup.parent)
    docs.update(p for p in layout._files(provenance) if p.suffix == '.json')
    if provenance == sort.staging_db.root() and sort.staging_db.refers_to(keys):
        raise RuntimeError('A staging receipt still references this backup. Retained.')
    runtime = layout.directory(backup.parent/'.mixie_state')
    if runtime.exists():
        for owner in runtime.iterdir():
            if owner.name in ('installers','archive-v2'):
                continue  # Archive readers are checked explicitly below.
            if owner.is_dir():
                docs.update(p for p in layout._files(owner) if p.suffix == '.json')
            elif owner.suffix == '.json':
                docs.add(owner)
    for p in (backup/layout.LEDGER, layout.ledger(backup)):
        if os.path.lexists(p):
            docs.add(p)
    for where in (layout.state(backup)/'deliveries', backup/'Originals'/'Shared'/'deliveries'):
        docs.update(layout._files(where))
    for p in sorted(docs):
        layout.regular(p)
        with p.open('rb') as stream:
            tail = b''
            for chunk in iter(lambda:stream.read(1024*1024),b''):
                data = tail + chunk
                if any(k in data for k in keys):
                    raise ValueError(f'Runtime state may reference a loose backup. Preserve original paths: {p}')
                tail = data[-overlap:]


def _external(backup, supplied):
    if supplied is None:
        raise ValueError('Supply the independently copied .backups directory using --backup-copy PATH.')
    mirror = layout.directory(Path(supplied).expanduser().absolute())
    project = backup.parent.absolute()
    if not mirror.is_dir() or mirror == project or mirror in project.parents or project in mirror.parents:
        raise ValueError('The independent backup mirror must be outside the project.')
    return mirror


def _locations(backup, name):
    old = backup/name
    held = layout.state(backup)/'v1-rollback'/'loose'/name
    if os.path.lexists(old) == os.path.lexists(held):
        raise ValueError(f'Expected exactly one preserved copy inside the project: {name}')
    return old, held, old if os.path.lexists(old) else held


def _archived_snapshots(backup):
    """Index receipt-bound purchases. Their bytes are verified before moving a snapshot."""
    from collections import defaultdict
    result = defaultdict(list)
    journal = layout.ledger(backup)
    document = layout.read(journal) if os.path.lexists(journal) else {}
    rows = list(document.get('finalized', {}).values())
    for transaction in document.get('completed', {}).values():
        rows.extend(transaction.get('albums') or [transaction])
    for row in rows:
        deliveries = row.get('originals', {}).get('deliveries', {})
        for source in row.get('sources', ()):
            ref = deliveries.get(source['name'], {}).get('archive')
            if ref:
                result[source['name']].append((source, ref))
    return result


def _verify_snapshot_purchase(backup, path, purchases):
    import mixie_shared_originals as originals
    if _kind(path.name) == 'staged_snapshot':
        meta = layout.read(path/'manifest.json')
        for source, ref in purchases.get(meta['import_name'], ()):
            if source['stage_hashes'] == meta['files']:
                originals.validate_archive(backup, source, ref)
                return
    raise ValueError(f'{path.name} has no independently verified purchase covering its contents. '
                     'Keep the item in place or supply a verified mirror with --backup-copy PATH.')


def plan(backup, mirror, *, archived=False, preserve_other=False):
    backup = Path(backup)
    if mirror is not None or not archived:
        mirror = _external(backup, mirror)
    record = _record(backup)
    items = {p.name:None for p in backup.iterdir() if _kind(p.name, preserve_other=preserve_other)}
    if record and record['phase'] != 'restored':
        items.update(record['items'])
    _verify_references(backup,items)
    purchases = _archived_snapshots(backup) if mirror is None and items else {}
    verified = {}
    for name, pinned in sorted(items.items()):
        old,held,source = _locations(backup,name)
        evidence = _evidence(source)
        if pinned and evidence != pinned:
            raise ValueError(f'Recorded snapshot checksum differs: {name}')
        if mirror is None and pinned and source == held and record['phase'] == 'shelved':
            pass  # Previously confirmed and still byte-identical at its recorded path.
        elif mirror is None:
            _verify_snapshot_purchase(backup,source,purchases)
        elif _evidence(mirror/name) != evidence:
            raise ValueError(f'Independent mirror or recorded checksum differs: {name}')
        verified[name] = evidence
    return {'version':1,'phase':'shelving','items':verified}


def relocate(backup, mirror=None, *, restore=False, archived=False, preserve_other=False):
    backup = Path(backup)
    if not layout.active(backup) or os.path.lexists(layout.state(backup)/layout.PENDING):
        raise ValueError('Finish archive activation before changing loose backup locations.')
    layout.audit(backup,deep=True)
    store = layout.state(backup)
    record = _record(backup)
    if restore:
        if not record or record['phase']=='restored':
            return
        record = {**record,'phase':'restoring'}
    else:
        if record and record['phase']=='restoring':
            raise ValueError('Resume unshelve before starting a new relocation.')
        record = plan(backup,mirror,archived=archived,preserve_other=preserve_other)
    if not record['items']:
        return
    for name, expected in record['items'].items():
        _,_,source = _locations(backup,name)
        if _evidence(source) != expected:
            raise ValueError(f'Legacy recovery contents changed: {name}')
    sort._atomic_json(store/RECORD,record)
    for name,expected in record['items'].items():
        old,held,source = _locations(backup,name)
        destination = old if restore else held
        if source != destination:
            layout.directory(destination.parent,create=True)
            layout.rename_noreplace(source,destination)
            sort._sync_directory(source.parent)
            sort._sync_directory(destination.parent)
        if _evidence(destination) != expected:
            raise ValueError(f'Relocated backup failed independent reread: {name}')
    finished = {**record,'phase':'restored' if restore else 'shelved'}
    if restore and any(row['kind'] == 'historical_entry' for row in finished['items'].values()):
        # Keep full recovery evidence and leave an active receipt that the
        # previous version can read after an explicit source-code rollback.
        digest = hashlib.sha256(json.dumps(finished, sort_keys=True).encode()).hexdigest()
        history = layout.directory(store/'restored-history',create=True)/(digest+'.json')
        if os.path.lexists(history):
            if layout.read(history) != finished:
                raise ValueError('Existing archive restoration record differs.')
        else:
            sort._atomic_json(history, finished)
        finished = {**finished, 'items':{name:row for name,row in finished['items'].items()
                                          if row['kind'] != 'historical_entry'}}
    sort._atomic_json(store/RECORD,finished)
