"""Explicit retirement of recognized pre-library-only backups.

A preview authorizes nothing. Apply requires a matching inventory, a full
readback of the current library ZIPs and a fresh check of the live files.
Never use a saved path as a deletion target. Only migration checks parked media.
"""
from collections import Counter
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import zipfile

from backups.coverage import Coverage
import constants
import mixie_archive_layout as layout
import mixie_finalizer as final
import backups.library as backup
import mixie_shared_originals as shared
import sort


def _id(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _files(folder):
    return {p: backup._stamp(p) for p in layout._files(folder)}


def _readback(root, library, notify=lambda _: None):
    hashes = sort.file_manifest(library)
    if not any(Path(name).suffix.lower() in constants.music_file_types for name in hashes):
        raise RuntimeError('No live library music. All history retained.')
    albums = backup.groups(library, hashes)
    for index, ((artist, album), files) in enumerate(sorted(albums.items()), 1):
        notify(f'Verifying album {index}/{len(albums)} · {artist} / {album}')
        print(f'[{index}/{len(albums)}] Verifying {artist} / {album}', flush=True)
        path = root / 'Library' / artist / (album + '.zip')
        saved, _, _ = backup.inspect_zip(path)
        if {k: v for k, v in saved.items() if k != backup.MANIFEST} != {
                k: v for k, (_, v) in files.items()}:
            raise RuntimeError(f'Current backup differs from {artist}/{album}. Run Backup Library first.')
    return hashes


def _receipt_candidates(state, hashes, library, *, retest_only=False):
    """Explain each old dependency using the same checks as history migration.

    No mutation or extra music reads. Only migration may write replacements.
    """
    closed = {row.get('fingerprint') for txn in state['completed'].values()
              for row in txn.get('albums', [])}
    by_hash = Counter(hashes.values()) if hashes is not None else None

    def covered(name, digest):
        # A historical absolute destination can be on a previous installation.
        target = Path(name)
        return ((target.is_relative_to(library) and '..' not in target.parts
                 and hashes.get(target.relative_to(library).as_posix()) == digest)
                or by_hash[digest] == 1)

    for key, row in state['finalized'].items():
        if row['originals'].get('format') != final.SHARED_ORIGINALS_FORMAT:
            continue
        if retest_only and not _retest_row(row):
            continue
        if key not in closed:
            yield key, None, 'cleanup not recorded as complete'
            continue
        entry = row.get('import_receipt', {})
        if not row.get('receipt') or entry.get('receipt') != row['receipt']:
            yield key, None, 'output receipts disagree or are missing'
            continue
        if hashes is None:
            yield key, None, 'need a migration preview to verify outputs'
            continue
        if not all(covered(name, digest) for name, digest in row['receipt'].items()):
            yield key, None, 'no exact verified output match'
            continue
        if any(os.path.lexists(src[k]) for src in row['sources'] for k in ('source', 'stage')):
            yield key, None, 'source or staging copy still present'
            continue
        reduced = deepcopy(row)
        refs = reduced['originals']
        refs['format'] = final.LIBRARY_ONLY_FORMAT
        for ref in refs['deliveries'].values():
            ref.pop('archive', None)
            ref.pop('library_retest', None)
        try:
            final._validate_shared_originals(reduced)
        except final.FINALIZATION_ERRORS:
            yield key, None, 'source ownership could not be verified'
            continue
        yield key, reduced, 'can use current backups'


def _receipt_message(counts):
    return 'Retest album receipts · ' + ' · '.join(f'{n} {reason}' for reason, n in counts.most_common())


def _retest_row(row):
    refs = row['originals'].get('deliveries')
    return isinstance(refs, dict) and any(isinstance(ref, dict) and ref.get('library_retest')
                                          for ref in refs.values())


def retest_summary(state, hashes, library):
    """A staging preview can explain pins, never release or promise to release one."""
    counts = Counter(reason for _, _, reason in _receipt_candidates(state, hashes, library, retest_only=True))
    if counts:
        return _receipt_message(counts)
    if any('library_retest' in json.dumps(txn) for txn in state['completed'].values()):
        return 'Earlier cleanup records refer to a retest. Preview migration to check dependencies'
    return ''


def _release_closed_pins(state, hashes, library, *, migration=None):
    """Drop dependencies only for completed, fully backed-up album receipts."""
    converted = {}
    counts = Counter()
    for key, reduced, reason in _receipt_candidates(state, hashes, library):
        row = state['finalized'][key]
        if _retest_row(row):
            counts[reason] += 1
        if reduced is None:
            continue
        converted[key] = (row, reduced)
        state['finalized'][key] = reduced
    if migration and counts:
        migration.retest_summary = _receipt_message(counts)
    completed = {}
    for key, txn in state['completed'].items():
        changed = False
        for i, row in enumerate(txn.get('albums', ())):
            pair = converted.get(row.get('fingerprint'))
            if pair and row == pair[0]:
                txn['albums'][i] = pair[1]
                changed = True
        if changed:
            identity = {'sources': txn['sources'], 'albums': txn['albums']}
            key = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            txn['id'] = key
        if key in completed:
            raise ValueError('Duplicate transaction identity. History retained.')
        completed[key] = txn
    state['completed'] = completed
    return len(converted)


def _original(path, coverage):
    with zipfile.ZipFile(path) as saved:
        if shared.MANIFEST_NAME not in saved.namelist() or saved.getinfo(shared.MANIFEST_NAME).file_size > 32*1024**2:
            return None
        desc = json.loads(saved.read(shared.MANIFEST_NAME))
    if not isinstance(desc, dict) or desc.get('type') != 'shared_original_delivery':
        return None
    ident = hashlib.sha256(shared._json(desc)).hexdigest()
    if not (path.stem.endswith('--' + ident[:16]) or
            (sort._is_sha256(path.stem) and path.stem == layout._sha(path))):
        return None
    if sort.zip_manifest(path) != shared._entries(desc):
        raise ValueError(f'Original archive changed: {path}')
    return ident if coverage.original(path, desc) else None


def _old_source(folder, coverage):
    record = layout.read(folder / 'manifest.json')
    identity = hashlib.sha256(record['import_name'].encode()).hexdigest()[:12] + '-' + _id(record)[:20]
    if (folder.name != identity or {p.name for p in folder.iterdir()} != {'original', 'manifest.json'}
            or sort.file_manifest(folder / 'original') != record['files']):
        raise ValueError(f'Unrecognized staging snapshot. Kept {folder}')
    return coverage.directory(folder / 'original', record['files'])


def _old_albums(root, albums, pins, coverage, queue):
    # Legacy versions and retained ZIPs may contain music that is no longer
    # present. Current or missing albums are handled by retention, never here.
    from backups.artist_folders import records
    artist_pins = set()
    for move in records():
        for info in move['albums'].values():
            artist_pins.add(info['previous'])
            if 'earlier' in info:
                artist_pins.add(info['earlier']['manifest'])
    single_pins = set()

    def retained(path, reason):
        if coverage.recovery:
            coverage.recovery.protected.append(f'{path.relative_to(root)} · {reason}')

    for record in layout._files(layout.state(root).parent / 'single-receipts'):
        if record.suffix == '.json':
            single_pins.update(layout.read(record)['tracks'])
    for name in ('Library', backup.RETAINED):
        for path in layout._files(root / name):
            if path.suffix != '.zip' or len(path.relative_to(root / name).parts) != 2:
                continue
            artist = path.parent.name
            # A current ZIP is required by design. Do not bury history that
            # needs attention under hundreds of routine current receipts.
            if name == 'Library' and (artist, path.stem) in albums:
                continue
            if path.name in pins:
                retained(path, 'receipt still refers to this archive')
                continue
            if name == 'Library':
                stem, _, suffix = path.stem.rpartition('--')
                if not re.fullmatch('[0-9a-f]{12,24}', suffix) or (artist, stem) not in albums:
                    retained(path, 'no matching current album for history cleanup')
                    continue
                inventory, _, stamp = backup.inspect_zip(path, album=stem)
                if not inventory[backup.MANIFEST].startswith(suffix):
                    retained(path, 'archive identifier mismatch')
                    continue
            else:
                inventory, _, stamp = backup.inspect_zip(path, retained=True)
                with zipfile.ZipFile(path) as saved:
                    stem = json.loads(saved.read(backup.MANIFEST))['album']
            if inventory[backup.MANIFEST] in single_pins:
                retained(path, 'single receipt dependency')
                continue
            if inventory[backup.MANIFEST] in artist_pins:
                retained(path, 'artist folder receipt dependency')
                continue
            files = albums.get((artist, stem))
            if not files or not coverage.same_album(path, inventory, files):
                retained(path, 'incomplete verified library coverage')
                if coverage.recovery:
                    coverage.archive(path, inventory)
                continue
            if stamp == backup._stamp(path):
                queue(path, 'superseded album ZIPs', stamp)
            else:
                retained(path, 'file changed')


def retire(token=None, *, migration=None):
    """Run under the ingest lock. Operate only on fixed, independently inventoried paths."""
    import archive
    root = sort._safe_directory(archive.backup_folder)
    library = sort._safe_directory(sort.music_library_folder)
    work = layout.state(root)
    marker = layout.active(root)
    if not marker or final._root() != root or root.name != '.backups':
        raise RuntimeError('Run Backup Library first.')
    state = final._state()
    if state['active'] or os.path.lexists(work / layout.PENDING):
        raise RuntimeError('Recover the active transaction before retiring history.')
    sessions = root.parent / '.mixie-retest-sessions'
    for store in (work, sessions, root):
        layout.directory(store)
        for source in (library, Path(sort.inbox_folder), Path(sort.staging_folder), sort.original_store()):
            if source.resolve().is_relative_to(store) or store.is_relative_to(source.resolve()):
                raise ValueError('Archive cleanup overlaps a live music folder.')
    old = _id(state)
    backup.report_retained(root)
    for tree in (root.parent / '.mixie_state' / 'superseded-singles',
                 library / '.mixie-pending-superseded-singles'):
        if tree.exists():
            held = sum(p.stat().st_size for p in layout._files(tree))
            print(f'Protected previous single records and files: {tree} ({held / 1024**3:.2f} GiB)')

    print('Checking current Music Library and reading back the album ZIPs…', flush=True)
    existing_zips = _files(root / 'Library')
    notify = migration.event if migration else lambda _: None
    hashes = _readback(root, library, notify)
    if _files(root / 'Library') != existing_zips:
        raise RuntimeError('Library backups changed during verification.')
    converted = _release_closed_pins(state, hashes, library, migration=migration)
    if migration:
        migration.changed_receipts = converted
    pins = json.dumps(state, ensure_ascii=False)
    coverage = Coverage(library, hashes, migration)
    protected = set()
    actions, stamps, changes = {}, {}, {}
    def queue(path, kind, stamp):
        stamps[path] = stamp
        actions[path] = kind

    _old_albums(root, backup.groups(library, hashes), pins, coverage, queue)

    # Only an explicit migration examines the former retest trees.
    if sessions.exists():
        for session in sorted(sessions.iterdir()):
            if not re.fullmatch('[a-f0-9]{24}', session.name):
                continue
            doc = session / 'session.json'
            data = layout.read(doc)
            parked = session / 'trees'
            if migration and os.path.lexists(parked):
                migration.parked_tree(doc, data, coverage, queue, pins)
            elif parked.exists():
                amount = sum(p.stat().st_size for p in layout._files(parked))
                print(f'Protected parked retest folders: {parked} ({amount / 1024**3:.2f} GiB)')
            if data.get('library_only'):
                continue
            if data.get('session') != session.name or data.get('state') not in ('ready', 'restored'):
                raise RuntimeError('Unfinished legacy retest. No history retired.')
            snapshot = Path(data['snapshot']).name
            if session.name in pins or snapshot in pins:
                # Retiring rollback must not release live receipt dependencies on
                # a second pass. They stay protected until the receipt changes.
                protected.add(snapshot)
                if data.get('rollback_retired'):
                    continue
            if snapshot not in protected:
                changes[doc] = data
    for path in layout._files(work / 'library-snapshots'):
        match = re.fullmatch(r'(MusicLibrary-[0-9a-f]{16}|FullLibrary-[0-9a-f]{20})\.zip', path.name)
        pinned = path.name in pins or path.name in protected
        if not match or pinned:
            if migration:
                reason = 'active restore or receipt dependency' if pinned else 'unknown snapshot layout'
                migration.protected.insert(0, f'{path.name} · {reason}')
                if match:
                    coverage.archive(path, sort.zip_manifest(path))
            print('Retained snapshot:', path.name)
            continue
        notify('Checking snapshot · ' + path.name)
        print('Checking snapshot', path.name, flush=True)
        before = backup._stamp(path)
        inventory = sort.zip_manifest(path)
        if not _id(inventory).startswith(path.stem.split('-')[1]) or before != backup._stamp(path):
            raise ValueError(f'Unexpected legacy snapshot inventory: {path}')
        if coverage.archive(path, inventory):
            queue(path, 'prior library ZIPs', before)
        elif migration:
            migration.protected.insert(0, f'{path.name} · incomplete verified library coverage')
    changes = {doc: data for doc, data in changes.items()
               if work / 'library-snapshots' / Path(data['snapshot']).name in stamps}
    if migration:
        changes.update(migration.parked)
    retired = set()
    for folder in (root / 'Originals', work / 'v1-rollback' / 'Originals'):
        for path in layout._files(folder):
            if path.suffix != '.zip':
                continue
            before = backup._stamp(path)
            notify('Checking old download · ' + path.name)
            print('Checking old download ZIP', path.name, flush=True)
            try:
                ident = _original(path, coverage)
            except (ValueError, zipfile.BadZipFile, NotImplementedError, KeyError) as error:
                if migration:
                    migration.protected.append(f'{path.name} · verification failed · {error}')
                print(f'Kept unverified original {path.name}: {error}')
                continue
            if not ident or ident in pins or path.name in pins or before != backup._stamp(path):
                if migration:
                    reason = ('incomplete verified coverage' if not ident
                              else 'active receipt dependency' if ident in pins or path.name in pins
                              else 'file changed')
                    migration.protected.append(f'{path.name} · {reason}')
                print('Retained original:', path.name)
                continue
            queue(path, 'original delivery ZIPs', before)
            retired.add(ident)
    for folder in sorted((work / 'source-snapshots').iterdir()) if layout.directory(work / 'source-snapshots').exists() else ():
        if not re.fullmatch(r'[0-9a-f]{12}-[0-9a-f]{20}', folder.name) or (folder.name in pins and not migration):
            continue
        before = _files(folder)
        notify('Checking old staging · ' + folder.name)
        print('Checking old staging snapshot', folder.name, flush=True)
        if not _old_source(folder, coverage) or folder.name in pins:
            if migration:
                reason = 'active receipt dependency' if folder.name in pins else 'incomplete verified coverage'
                migration.protected.append(f'{folder.name} · {reason}')
            continue
        if _files(folder) != before:
            raise RuntimeError('Legacy staging snapshot changed.')
        for path in before:
            queue(path, 'staging snapshots', before[path])
    if not stamps and not migration:
        if token:
            raise RuntimeError('Preview changed. No deletions. Preview again.')
        print('No eligible legacy backups. Active references and unknown files were retained.')
        return
    records = sorted((str(path), stamp) for path, stamp in stamps.items())
    check = _id(['recording-coverage-v1', str(library), hashes, old, marker, records, sorted((str(k), v) for k,v in existing_zips.items()), {str(k): v for k, v in changes.items()}])[:20]
    totals = Counter()
    for path, kind in actions.items():
        totals[kind] += stamps[path][2]
    if migration:
        # Include the proposed receipt conversions. Their eligibility depends
        # on live source paths as well as the contents of the receipt ledger.
        if not migration.review(_id([check, state]), totals, changes):
            return
        token = check
    print(f'Current library verified: {len(hashes):,} files in {library}')
    print(f'Eligible backup history under {root} and {work}:')
    for kind, size in totals.items():
        print(f'{kind}: {size / 1024**3:.2f} GiB ({size:,} bytes)')
    print('This permanently discards earlier versions and original downloads in these backups,')
    print('including older tags, covers and sidecars. Every recognized track has a verified copy.')
    print('This ends rollback for these older retests:')
    print(', '.join(path.parent.name for path in changes) or 'None')
    if not migration:
        print('Parked library, Inbox, staging and provenance trees remain untouched.')
    if not token:
        print('Preview only. To discard this exact set, use:')
        print('.venv/bin/python mixie.py --retire-backups --discard-history ' + check)
        return
    if token != check:
        raise RuntimeError('Preview changed. No deletions. Preview again.')
    if _id(final._state()) != old or marker != layout.active(root) or sort.file_manifest(library) != hashes:
        raise RuntimeError('Live inventory changed. No deletions.')
    if _files(root / 'Library') != existing_zips or any(backup._stamp(p) != stamp for p, stamp in stamps.items()):
        raise RuntimeError('Archive inventory changed. No deletions.')
    # Discharge completed metadata dependencies durably before unlinking any
    # bytes. An interruption leaves extra backups, never a live dangling pin.
    final._write(state)
    for doc, data in changes.items():
        if layout.read(doc) != data:
            raise RuntimeError('Retest changed during retirement.')
        data['rollback_retired'] = True
        # A covered parked file can retire rollback even when the recovery
        # ZIP is still needed by a receipt or contains unmatched material.
        snapshot = work / 'library-snapshots' / Path(data['snapshot']).name
        if snapshot in stamps and snapshot.name not in protected and snapshot.name not in pins:
            data['library_only'] = True
        sort._atomic_json(doc, data)
    marker['retired_originals'] = sorted(set(marker.get('retired_originals', ())) | retired)
    sort._atomic_json(work / layout.MARKER, marker)
    order = sorted(stamps, key=lambda p: p.name == 'manifest.json')
    for index, path in enumerate(order, 1):
        if index == 1 or index % 25 == 0 or index == len(order):
            notify(f'Retiring verified history · {index}/{len(order)}')
        if backup._stamp(path) != stamps[path]:
            raise RuntimeError('Changed backup retained. Preview remaining history again.')
        path.unlink()
        sort._sync_directory(path.parent)
    for tree in (root / 'Originals', work / 'library-snapshots', work / 'source-snapshots',
                 work / 'v1-rollback' / 'Originals'):
        for parent, _, _ in os.walk(tree, topdown=False):
            if not any(Path(parent).iterdir()):
                Path(parent).rmdir()
    if migration:
        for tree in migration.folders:
            for parent, _, _ in os.walk(tree, topdown=False):
                if not any(Path(parent).iterdir()):
                    Path(parent).rmdir()
        migration.summary = ('Migration complete. Current backups and unmatched recordings kept.\n'
                             f'{sum(totals.values()) / 1024**3:.2f} GiB of selected history removed.')
    print('Retired the approved backup history. Current album ZIPs retained.')
