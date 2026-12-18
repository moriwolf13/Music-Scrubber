"""Prove library-derived deliveries and reconcile each retest input with live evidence."""
from collections import defaultdict
from functools import lru_cache
import os
from pathlib import Path

import backups.library as backups
import constants
import mixie_full_retest as full
import mixie_progress as progress
import mixie_retest as rt
import mixie_staging as staging
import sort


def _check_album(folder, files, rows, archive):
    """Compare local bytes with completed imports. Never open paths from a receipt."""
    sort._safe_directory(archive.parent, missing_ok=True)
    if not os.path.lexists(archive):
        return 'Missing ZIP', []
    stamp = backups._stamp(archive)
    if not rows:
        return 'No import receipt', []
    matches = [row for row in rows if row.get('library_hashes') == files]
    if any(len(row.get('library_hashes') or {}) > len(files) for row in rows):
        from backups import singles
        matches.extend(singles.reduced_snapshots(rt.BACKUP, folder, files, rows))
    if not matches:
        return 'Library files changed', []
    digest = sort.file_checksum(archive).hex()
    if backups._stamp(archive) != stamp:
        raise RuntimeError(f'Backup changed during library check: {archive.name}')
    covered = set()
    for row in matches:
        saved = row.get('library') or {}
        entries = saved.get('entries') or {}
        if (saved.get('path') != str(archive) or saved.get('file_sha256') != digest
                or not sort._is_sha256(entries.get(backups.MANIFEST))
                or {k:v for k,v in entries.items() if k != backups.MANIFEST} != files):
            continue
        proof = row.get('import_receipt') or {}
        receipt = proof.get('receipt') or {}
        if not receipt or receipt != row.get('receipt'):
            continue
        for item in (proof.get('input_map') or {}).values():
            target = item.get('destination')
            checksum = item.get('destination_sha256')
            if sort._is_sha256(checksum) and receipt.get(target) == checksum:
                covered.add((str(rt.finalizer.live_path(target)), checksum))
    if not covered:
        return 'ZIP or receipt differs', []
    extra = [name for name, value in files.items()
             if full.audio_file(name) and (str(folder / name), value) not in covered]
    if extra:
        return 'Check extra tracks', extra
    return 'Unchanged', []


def quick_check():
    """Offline comparison only. This result never approves an import or cleanup."""
    from backups.artist_folders import current_row
    with rt._engine_lock(), progress.task('Quick library check', 'Music Library'):
        data = full.inventory()
        library = data['library']
        state = rt.finalizer._state()
        by_folder = defaultdict(list)
        for row in state['finalized'].values():
            row = current_row(rt.BACKUP, row)
            by_folder[row.get('library_root')].append(row)
        for batch in state['completed'].values():
            for row in batch.get('albums') or [batch]:
                row = current_row(rt.BACKUP, row)
                by_folder[row.get('library_root')].append(row)
        root = sort._safe_directory(rt.BACKUP / 'Library', missing_ok=True)
        albums, outside, seen = [], [], set()
        groups = backups.groups(library, data['library_hashes'])
        for (artist, album), items in sorted(groups.items()):
            files = {n: value for n, (_, value) in items.items()}
            count = sum(full.audio_file(n) for n in files)
            if artist == backups.EXTRAS or not count:
                outside.extend(n for n in files if full.audio_file(n))
                continue
            name = artist + '/' + album
            folder = library / name
            archive = root / artist / (album + '.zip')
            seen.add(archive)
            with progress.task(album, 'Checking album ZIPs'):
                status, extra = _check_album(folder, files, by_folder[str(folder)], archive)
            supported = any(Path(n).suffix.lower() in constants.music_file_types for n in files)
            albums.append(dict(name=name, tracks=count, status=status if supported else 'Unsupported audio',
                               extra=extra, key=full.selection_key(library, name, files) if supported else None))
        # A removed album has no live files to group. Surface its ZIP separately.
        missing = []
        if root.is_dir():
            for artist in sorted(root.iterdir()):
                if artist.name == backups.EXTRAS or artist.is_symlink() or not artist.is_dir():
                    continue
                for archive in sorted(artist.glob('*.zip')):
                    if archive not in seen:
                        missing.append(artist.name + '/' + archive.stem)
        return dict(library=str(library), albums=albums, missing=missing, outside=outside,
                    tracks=data['audio'], unchanged=sum(a['status'] == 'Unchanged' for a in albums))


def check_summary(result):
    return (f"Albums unchanged {result['unchanged']} / {len(result['albums'])} · "
            f"Tracks {result['tracks']} · Backup only {len(result['missing'])} · "
            f"Loose tracks {len(result['outside'])}")


def check_text(result):
    lines = ['Quick library check · ' + check_summary(result)]
    for album in result['albums']:
        lines.append(f"  {album['status']} · {album['name']} · {album['tracks']} tracks")
        lines.extend('    No direct import mapping · ' + path for path in album['extra'])
    for name in result['missing']:
        lines.append('  Backup only · ' + name)
    for name in result['outside']:
        lines.append('  Outside album folders · ' + name)
    return '\n'.join(lines)


@lru_cache(maxsize=2)
def _read_session(folder, stamp):
    return rt._json(folder/'session.json',{})


def details(identifier):
    folder = full.session_path(identifier)
    return _read_session(folder,(folder/'session.json').stat().st_ctime_ns)


@lru_cache(maxsize=2)
def deliveries(identifier):
    groups = {}
    data = details(identifier)
    inputs = {prefix: name for name, prefix in data.get('album_inputs', {}).items()}
    for path,digest in data['hashes'].items():
        name,sep,rest = path.partition('/')
        if sep:
            album, _, member = rest.partition('/')
            label = inputs.get(name + '/' + album)
            if label:
                name, rest = label, member
        groups.setdefault(name,{})[rest if sep else name] = digest
    return groups


def extra_inputs():
    identifier = full.current()
    data = details(identifier)
    extras = set()
    for name,meta in data['inputs'].items():
        path = Path(sort.inbox_folder)/name
        if meta['kind']=='file' and not full.audio_file(name) and path.is_file() and not path.is_symlink():
            stat = path.stat()
            if ((stat.st_dev,stat.st_ino)==(meta['device'],meta['inode'])
                    and sort.file_checksum(path).hex()==data['hashes'][name]):
                extras.add(name)
    return extras


@lru_cache(maxsize=3)
def _verify_image(identifier, path, identity):
    if not rt._verify_snapshot(path,details(identifier)['hashes']):
        raise RuntimeError('The library retest recovery ZIP is missing.')
    now = path.stat()
    if (now.st_dev,now.st_ino,now.st_size,now.st_ctime_ns) != identity:
        raise RuntimeError('The library retest archive changed during verification.')


def image(identifier):
    data = details(identifier)
    path = Path(data['snapshot'])
    # The deterministic name ties this image to the complete inventory. Support a subsequent archive migration.
    current = rt._library_snapshot_path(data['hashes'])
    legacy = rt.BACKUP / 'Library' / current.name
    if path not in (current,legacy):
        raise ValueError('Unexpected library retest ZIP path.')
    if not path.exists():
        path = current
    rt._directory(path.parent)
    rt._regular(path)
    s = path.stat()
    _verify_image(identifier,path,(s.st_dev,s.st_ino,s.st_size,s.st_ctime_ns))
    return path


def reference(source, identifier=None):
    name = source.get('source_name','')
    expected = identifier or full.current()
    if not expected:
        return None
    folder = full.session_path(expected)
    bound = rt._json(folder/'occurrences.json',{})
    if bound.get(name) != {'name':source['name'],'transaction':source['provenance']['transaction_id']}:
        return None
    if (source['source_kind'] != details(expected)['inputs'][name]['kind']
            or source['stage_hashes'] != deliveries(expected).get(name)):
        raise ValueError('Library retest delivery differs from its recovery inventory.')
    if details(expected).get('library_only'):
        return None
    image(expected)
    return expected


def report(service):
    identifier = full.current()
    if not identifier:
        return None
    folder = full.session_path(identifier)
    data = details(identifier)
    bound = rt._json(folder/'occurrences.json',{})
    owners = {b['name']:(name,b['transaction']) for name,b in bound.items()}
    tracks = {p:'Unaccounted' for p in data['hashes'] if full.audio_file(p)}

    def original(owner, relative):
        label = owners[owner][0]
        prefix = data.get('album_inputs', {}).get(label, label)
        return prefix+'/'+relative if data['inputs'][label]['kind']=='directory' else relative

    def members(plan,leaf):
        for origin in plan.get('tracks',{}).get(leaf,[]):
            owner,relative = origin.split('/',1)
            if owner in owners and plan.get('transactions',{}).get(owner)==owners[owner][1]:
                source = original(owner,relative)
                if source in tracks:
                    yield origin,source

    plans = staging.records()
    for issue in service.load_review_queue():
        plan = plans.get(issue.get('import_name'),{})
        for path in issue.get('tracks',[]):
            leaf = Path(path).relative_to(issue['import_name']).as_posix()
            for _, relative in members(plan,leaf):
                tracks[relative] = 'Needs review'
    final = rt.finalizer._state()
    rows = list(final['finalized'].values())
    for closed in final['completed'].values():
        rows.extend(closed.get('albums') or [closed])
    entries = dict(service._verified_imports())
    for row in rows:
        if row.get('import_receipt'):
            entries[row['fingerprint']] = row['import_receipt']
    library = sort._safe_directory(sort.music_library_folder)
    by_digest = None
    def live_matches(digest):
        nonlocal by_digest
        if data.get('selected_albums'):
            # A selected retest cannot prove uniqueness across unselected
            # albums. Report missing mappings instead of sweeping the library.
            return 0
        if by_digest is None:
            from collections import Counter
            by_digest = Counter(value for name, value in sort.file_manifest(library).items()
                                if full.audio_file(name))
        return by_digest[digest]
    for entry in entries.values():
        envelope = entry.get('source_manifest',{})
        plan = envelope.get('provenance') or {}
        for relative, mapping in entry.get('input_map',{}).items():
            leaf = Path(relative).relative_to(envelope['import_name']).as_posix()
            owned = list(members(plan,leaf))
            owner = envelope['import_name']
            if not owned and owner in owners and plan.get('transaction_id')==owners[owner][1]:
                source = original(owner,leaf)
                if source in tracks:
                    owned = [(owner+'/'+leaf,source)]
            if not owned:
                continue
            destination = rt.finalizer.live_path(mapping['destination'])
            digest = mapping['destination_sha256']
            bound_output = sort._is_sha256(digest) and entry['receipt'].get(mapping['destination']) == digest
            inside = destination.is_relative_to(library) and '..' not in destination.parts
            valid = (bound_output and inside and not any(p.is_symlink() for p in destination.parents)
                     and destination.is_file() and not destination.is_symlink()
                     and sort.file_checksum(destination).hex() == digest)
            reason = 'Failed verification' if inside else 'Outside current library'
            if bound_output and (not inside or (not any(p.is_symlink() for p in destination.parents)
                                                 and not destination.exists())):
                # A moved library can be recognized by unique, exact content.
                # Never open the external destination or repair a receipt by name.
                valid = live_matches(digest) == 1
                if live_matches(digest) > 1:
                    reason = 'Ambiguous destination'
            representative = plan.get('origins',{}).get(leaf,owner+'/'+leaf)
            for origin, source in owned:
                if not valid:
                    tracks[source] = reason
                elif origin==representative:
                    tracks[source] = 'Imported'
                elif (data['hashes'][source]==mapping['source_sha256']
                      or plan.get('fingerprint_copies',{}).get(leaf,{}).get('sources',{}).get(origin)==data['hashes'][source]):
                    tracks[source] = 'Confirmed redundant'
    # A retest leaves the library in place. A byte match without an import
    # mapping proves presence only. Never count it as a successful import.
    from collections import Counter
    input_counts = Counter(data['hashes'][source] for source in tracks)
    for source, status in tracks.items():
        if status != 'Unaccounted' or Path(source).suffix.lower() not in constants.music_file_types:
            continue
        digest = data['hashes'][source]
        if sort._is_sha256(digest) and live_matches(digest):
            tracks[source] = ('Present without receipt' if live_matches(digest) == input_counts[digest] == 1
                              else 'Ambiguous destination')
    counts = {state:sum(item==state for item in tracks.values()) for state in
              ('Imported','Confirmed redundant','Needs review','Failed verification','Unaccounted')}
    for reason in ('Outside current library', 'Ambiguous destination', 'Present without receipt'):
        if reason in tracks.values():
            counts[reason] = list(tracks.values()).count(reason)
    snapshot = rt.BACKUP / 'Library' if data.get('library_only') else image(identifier)
    assets = sorted(set(data['hashes'])-set(tracks))
    result = dict(session=identifier,counts=counts,tracks=tracks,archived_assets=assets,snapshot=str(snapshot))
    if data.get('selected_albums'):
        result['selected_albums'] = data['selected_albums']
    sort._atomic_json(folder/'results.json',result)
    return result


def display(result):
    if not result:
        print('There is no active library retest.')
        return
    if result.get('selected_albums'):
        print(f"Selected albums only · {len(result['selected_albums'])} albums")
    print('Library retest results · '+' · '.join(f'{n} {k.lower()}' for k,n in result['counts'].items()))
    for path,state in result['tracks'].items():
        print(f'  {state} · {path}')
    print(f"{len(result['archived_assets'])} additional files preserved in {result['snapshot']}")
    for path in result['archived_assets']:
        print(f'  Archived asset · {path}')

