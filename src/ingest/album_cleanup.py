"""Retire whole album directories from a shared artist folder.

The original import receipts stay immutable. The remaining tracks keep their
transaction ID, so pending reviews and retest reports still point at the same
files. Only the physical inventory gets smaller.
"""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path

import mixie_finalizer as final
import mixie_staging as staging
import sort


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def retired(row, source, current):
    """Recognize a closed receipt without accepting it as a live cleanup claim."""
    original = source['provenance']
    if (not current or row['sources'] != [source] or source['source_kind'] != 'directory'
            or _digest(row) not in current.get('retired_albums', ())):
        return False
    remaining = current['payload_hashes']
    return (current == {**original, 'payload_hashes': remaining, 'retired_albums': current['retired_albums']}
            and remaining.items() < original['payload_hashes'].items()
            and all(path.partition('/')[2] not in remaining for path in row['source_claims'][source['name']]))


@dataclass
class Selection:
    source: dict
    plans: dict
    folders: dict
    remaining: dict


def select(component, rows):
    """Return a partition only when every finished view owns whole branches.

    ZIPs, loose tracks, interleaved editions and plans spanning different
    downloads use the existing whole-delivery cleanup. Never infer ownership
    from an artist, album title or filename.
    """
    if not rows or len(rows[0]['sources']) != 1:
        return None
    source, = rows[0]['sources']
    name = source['name']
    record = source['provenance']
    if (source['source_kind'] != 'directory' or record.get('occurrence_id')
            or record.get('adopted_legacy') or not record.get('album_organization')
            or any(plan.get('direct') or plan['transactions'] != {name: record['transaction_id']}
                   for plan in component.values())):
        return None

    finished = defaultdict(set)
    backed_up = defaultdict(set)
    claimed = set()
    for row in rows:
        if row['sources'] != [source] or row['originals'].get('format') != final.LIBRARY_ONLY_FORMAT:
            return None
        album = row['import_name']
        if row['import_receipt']['source_manifest']['provenance'] != component[album]:
            raise RuntimeError('Album ownership changed before cleanup.')
        backed_up[album].update(row['library_hashes'].values())
        finished[album].update(Path(t).relative_to(album).as_posix() for t in row['tracks'])
        leaves = final._claimed_audio(name, row['source_claims'][name], source['stage_hashes'])
        if claimed.intersection(leaves):
            raise RuntimeError('Album receipts overlap.')
        claimed.update(leaves)

    plans = {album: component[album] for album in finished}
    if any(finished[album] != set(plan['tracks']) for album, plan in plans.items()):
        return None
    roots = {path.partition('/')[0] for path in claimed}
    if (not roots or any('/' not in p for p in claimed)
            or any(not final._safe_filename(n) or staging.DISC.fullmatch(n) for n in roots)):
        return None

    # Shared artwork and other albums' inputs must stay in place. A staging
    # view may have collapsed identical files differing only in capitalization.
    assets = set()
    for album, plan in component.items():
        for leaf, origin in plan['origins'].items():
            path = origin.split('/', 1)[1]
            if album not in plans:
                if path.partition('/')[0] in roots:
                    return None
            elif leaf not in plan['tracks']:
                digest = plan['payload_hashes'][leaf]
                if digest in backed_up[album]:
                    assets.add((path.casefold(), digest))
        if album not in plans and any(p.split('/')[1] in roots for paths in plan['tracks'].values() for p in paths):
            return None

    folders, remaining = defaultdict(dict), {}
    for path, checksum in source['stage_hashes'].items():
        folder, _, member = path.partition('/')
        if folder not in roots:
            remaining[path] = checksum
            continue
        if Path(path).suffix.lower() in staging.AUDIO:
            if path not in claimed:
                return None
        elif (path.casefold(), checksum) not in assets:
            return None
        folders[folder][member] = checksum
    if not any(Path(p).suffix.lower() in staging.AUDIO for p in remaining):
        return None
    return Selection(source, plans, dict(folders), remaining)


def _check_receipts(rows):
    """Bind each input to a unique output before using an old review receipt."""
    import mixie
    for row in rows:
        entry = row['import_receipt']
        manifest = entry['source_manifest']
        if (row['receipt'] != entry['receipt']
                or final._fingerprint(mixie, row, manifest) != row['fingerprint']):
            raise RuntimeError('Album receipt changed before cleanup.')
        mixie._validate_input_map(entry, row, manifest)


def _updated_record(selection, rows):
    old = selection.source['provenance']
    return {**old, 'payload_hashes': selection.remaining,
            'retired_albums': [*old.get('retired_albums', []), *map(_digest, rows)]}


def _views(plans):
    for name, plan in plans.items():
        active = sort._safe_directory(sort.staging_folder) / name
        parked = staging._held(plan)
        if os.path.lexists(active) and os.path.lexists(parked):
            raise RuntimeError('Both pending and archived views exist for ' + name)
        if staging.compacted(plan):
            continue
        yield name, staging.working_folder(plan), plan['payload_hashes']


def clean(selection, rows, *, apply, progress=None):
    """Check both copies and the library ZIP before recording any move."""
    source = selection.source
    missing = not os.path.lexists(source['source'])
    if not missing and any(row['originals']['deliveries'][source['name']].get('unavailable') for row in rows):
        raise RuntimeError('A new Inbox delivery occupies a staging-only source.')
    if progress:
        progress(f"Checking {len(selection.folders)} album folders in {source['source_name']}")
    _check_receipts(rows)
    final._check_retained_source(source, stage_only=missing)
    device = final._root().stat().st_dev
    for path in [source['stage']] + ([] if missing else [source['source']]):
        if any((Path(path) / folder).stat().st_dev != device for folder in selection.folders):
            raise RuntimeError('The album and cleanup quarantine are on different filesystems.')
    for name, view, hashes in _views(selection.plans):
        if progress:
            progress(f'Checking staged files for {name}')
        if view.stat().st_dev != device:
            raise RuntimeError('Staging and cleanup quarantine are on different filesystems.')
        if sort.file_manifest(view) != hashes:
            raise RuntimeError('Edited staged album retained: ' + name)
    if progress:
        progress(f"Verifying library files and ZIPs for {source['source_name']}")
    final._validate_archives({'albums': rows}, prepare_revisions=apply)
    if not apply:
        return

    state = final._state()
    if state['active'] is not None:
        raise RuntimeError('Previous cleanup transaction has not recovered.')
    data = {'scope': 'album_folders', 'sources': [source], 'albums': rows, 'inbox_absent': missing}
    state['active'] = {**data, 'id': _digest(data), 'phase': 'prepared'}
    final._write(state)
    resume(state, progress=progress)


def resume(state, *, progress=None):
    """Rebuild paths from the checked receipts even after an interrupted move."""
    txn = state['active']
    rows = txn['albums']
    source, = txn['sources']
    if (_digest({k: v for k, v in txn.items() if k not in ('id', 'phase')}) != txn['id']
            or any(state['finalized'].get(r['fingerprint']) != r for r in rows)):
        raise RuntimeError('Album cleanup journal differs from verified receipts.')
    _check_receipts(rows)
    saved = staging.records()
    component = {n: p for n, p in saved.items() if source['name'] in p['transactions']}
    for row in rows:
        name = row['import_name']
        if name not in saved and txn['phase'] == 'purging':
            component[name] = row['import_receipt']['source_manifest']['provenance']
    selection = select(component, rows)
    if not selection or selection.source != source:
        raise RuntimeError('The shared album folders are no longer independent.')
    updated = _updated_record(selection, rows)
    current = sort.staging_provenance(source['name'], verify_payload=False)
    if current != source['provenance'] and not (txn['phase'] == 'purging' and current == updated):
        raise RuntimeError('Shared source changed during cleanup.')
    if txn['inbox_absent'] and os.path.lexists(source['source']):
        raise RuntimeError('Inbox delivery appeared during staging-only cleanup.')
    if not txn['inbox_absent'] and any(row['originals']['deliveries'][source['name']].get('unavailable')
                                       for row in rows):
        raise RuntimeError('A staging-only receipt cannot retire Inbox files.')
    if progress:
        progress(f"Rechecking backups and moving verified folders for {source['source_name']}")
    final._validate_archives(txn)

    quarantine = final._quarantine_root(txn['id'])
    items = []
    names = {'albums': set(selection.plans), 'stage': set(selection.folders)}
    roots = {'stage': Path(source['stage'])}
    if not txn['inbox_absent']:
        roots['inbox'] = Path(source['source'])
        names['inbox'] = set(selection.folders)
    for category, root in roots.items():
        sort._safe_directory(root)
        for folder, hashes in selection.folders.items():
            items.append((root / folder, quarantine / category / folder, hashes, 'directory'))
    for name, view, hashes in _views(selection.plans):
        items.append((view, quarantine / 'albums' / name, hashes, 'directory'))
    final._check_quarantine(quarantine, names)
    final._purge_items(state, quarantine, items, categories=names, progress=progress)

    # Both writes are replayable. Keep the journal until the new inventory
    # and the index without the retired views are durable.
    sort._write_staging_provenance(source['name'], updated)
    for name in selection.plans:
        saved.pop(name, None)
    staging._save(saved)
    staging.clear_markers(selection.plans.values())
    state['active'] = None
    final._write(state)
    report = final._observed.get()
    if report is not None:
        report['album_folders'].update(source['source_name'] + '/' + n for n in selection.folders)
    return True
