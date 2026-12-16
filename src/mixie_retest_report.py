"""Prove library-derived deliveries and reconcile each retest input with live evidence."""
from functools import lru_cache
from pathlib import Path

import mixie_full_retest as full
import mixie_retest as rt
import mixie_staging as staging
import sort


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
    import constants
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
    sort._atomic_json(folder/'results.json',result)
    return result


def display(result):
    if not result:
        print('There is no active library retest.')
        return
    print('Library retest results · '+' · '.join(f'{n} {k.lower()}' for k,n in result['counts'].items()))
    for path,state in result['tracks'].items():
        print(f'  {state} · {path}')
    print(f"{len(result['archived_assets'])} additional files preserved in {result['snapshot']}")
    for path in result['archived_assets']:
        print(f'  Archived asset · {path}')

