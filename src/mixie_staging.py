"""Offline album staging. Physical delivery snapshots keep their original identities."""
from __future__ import annotations

from collections import Counter, defaultdict
from functools import lru_cache
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata

from mutagen import MutagenError

import constants
import ingest.pairing as pairing
from ingest import records as staging_db
from mixie_versions import compilation_credit
import sort
import tag


KIND = 'organized_album'
DISC = re.compile(r'(?:disc|disk|cd)[ ._-]*0*([1-9]\d*)(?:\s+of\s+\d+)?', re.I)
GENERIC = {'', '.', 'inbox', 'download', 'downloads', 'music', 'unsorted', 'unknown', 'unknown album',
           'tracks', 'flac', 'mp3', 'albums', 'drop', 'entire library drop'}
AUDIO = constants.music_file_types


def normalize(value):
    return ' '.join(unicodedata.normalize('NFC', value).casefold().split())


def _field(track, name):
    return ' & '.join(dict.fromkeys(v.strip() for v in track.get(name, ()) if v.strip()))


def _location():
    return staging_db.root() / staging_db.ALBUMS


@lru_cache(maxsize=1)
def _read_index(path, stamp):
    data = staging_db.read(path)
    if data is None:
        return {}
    if data.get('version') != 1 or not isinstance(data.get('albums'), dict):
        raise ValueError('Invalid album staging index.')
    for name, plan in data['albums'].items():
        checked_plan(name, plan)
    return data['albums']


def records():
    path = _location()
    revision = staging_db.revision(path)
    return dict(_read_index(path, revision)) if revision else {}


def _save(albums):
    path = _location()
    sort._safe_directory(path.parent, create=True)
    staging_db.write(path, {'version': 1, 'albums': albums})
    if not albums:
        staging_db.prune_empty()


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:10]


def _name(label, taken, identity, *, suffix=''):
    try:
        base = sort.safe_path_part(label)
    except ValueError:
        base = 'Track' if suffix else 'Unsorted'
    base = base.replace('--mixie-', '--mixie_')
    candidate = base + suffix
    count = 0
    while normalize(candidate) in taken:
        count += 1
        candidate = f'{base} [{_digest(identity + str(count))}]{suffix}'
    taken.add(normalize(candidate))
    return candidate


def _context(leaf, source):
    parts = list(Path(leaf).parent.parts)
    if source['source_kind'] != 'file':
        outer = source.get('staging_input') or source['source_name']
        parts.insert(0, Path(outer).stem if source['source_kind'] == 'zip' else outer)
    disc, folder = None, ''
    for part in reversed(parts):
        match = DISC.fullmatch(part)
        if match:
            disc = disc or int(match[1])
        elif normalize(part) not in GENERIC:
            folder = part
            break
    return folder, disc


def _inventory(sources):
    rows = []
    next_progress = time.monotonic() + 5
    for name, source in sorted(sources.items()):
        base = sort.delivery_folder(source)
        for leaf, digest in sorted(source['payload_hashes'].items()):
            path = base / leaf
            if path.suffix.lower() not in AUDIO:
                continue
            if time.monotonic() >= next_progress:
                print(f"Read tags for {len(rows)} tracks · {source['source_name']}", flush=True)
                next_progress = time.monotonic() + 5
            try:
                metadata = tag.read_track_metadata(path) or {}
            except (MutagenError, ValueError, OSError):
                metadata = {}
            folder, folder_disc = _context(leaf, source)
            album = _field(metadata, 'album')
            # A real title such as "Music" can be supplied as an album tag.
            provisional = normalize(album) in ('', 'unknown', 'unknown album')
            album = (folder or 'Unknown Album') if provisional else album
            artist = compilation_credit(_field(metadata, 'artist'))
            album_artist = compilation_credit(_field(metadata, 'album_artist'))
            if provisional and ' - ' in album:
                prefix, candidate = album.split(' - ', 1)
                if normalize(prefix) in {normalize(v) for v in (artist, album_artist) if v} and candidate.strip():
                    album = candidate.strip()
            disc, _ = tag.parse_disc_number(metadata.get('disc_number'))
            number, _ = tag.parse_track_number(metadata.get('track_number'))
            disc_totals = tag.get_disc_totals(metadata) if metadata else set()
            branch = Path(leaf).parent
            while branch.parts and (DISC.fullmatch(branch.name) or normalize(branch.name) in GENERIC):
                branch = branch.parent
            totals=tag.get_track_totals(metadata) if metadata else set()
            rows.append(dict(source=name, leaf=leaf, branch=branch.as_posix(), path=path, digest=digest, album=album,
                             artist=artist, credit=album_artist, song=pairing.song(metadata),
                             release=_field(metadata,'local_release_id'), catalog=_field(metadata,'catalog_number'),
                             total=next(iter(totals)) if len(totals)==1 else None, position=number,
                             disc=disc or folder_disc or 1, disc_folder=bool(folder_disc or any(n > 1 for n in disc_totals)),
                             provisional=provisional))
    nearby = defaultdict(set)
    for r in rows:
        if not r['provisional']:
            nearby[r['source'], r['branch']].add(r['album'])
    for r in rows:
        labels = nearby[r['source'], r['branch']]
        if r['provisional'] and len(labels) == 1:
            r['album'] = next(iter(labels))
    return rows


def _album_groups(rows):
    titles = defaultdict(list)
    for row in rows:
        titles[normalize(row['album'])].append(row)
    for title, members in sorted(titles.items()):
        if title == 'unknown album' and all(r['provisional'] for r in members):
            for row in members:
                row['label_artist'] = 'Unknown Artist'
                row['unknown'] = True
            yield members
            continue
        credits = defaultdict(set)
        for r in members:
            if r['artist'] and r['credit']:
                credits[normalize(r['artist'])].add(r['credit'])
        collection = any(normalize(r['credit']) == 'various artists' for r in members) or bool(
            re.search(r'\b(soundtrack|ost|compilation)\b', title))
        # A guest credit can describe one song on a single album. Scope
        # these inferences to tracks supplied together in the same branch.
        by_branch = defaultdict(list)
        for row in members:
            by_branch[row['source'], row.get('branch')].append(row)
        branch_leads = {}
        for key, group in by_branch.items():
            primary = [re.split(r'\s+(?:feat\.?|ft\.?|featuring)\s+', row['artist'] or '',
                                maxsplit=1, flags=re.I)[0].strip() for row in group]
            votes = Counter(normalize(v) for v in primary if v)
            if not votes:
                continue
            lead, count = votes.most_common(1)[0]
            explicit = {normalize(row['credit']) for row in group if row['credit']}
            if count * 2 <= len(group) or explicit - {lead} or collection:
                continue
            slots = {(row['disc'], int(row['position'])) for row in group if row.get('position')}
            contiguous = (len(group) >= 3 and slots == {(1,n) for n in range(1,len(group)+1)}
                          and all(row.get('total') in (None,len(group)) for row in group))
            branch_leads[key] = (next(v for v in primary if normalize(v) == lead), contiguous)
        buckets = defaultdict(list)
        for r in members:
            credit = r['credit']
            if not credit:
                known = credits[normalize(r['artist'])]
                if len({normalize(value) for value in known}) == 1:
                    credit = min(known)
                elif (inferred := branch_leads.get((r['source'], r.get('branch')))) and (
                        inferred[1] or normalize(re.split(r'\s+(?:feat\.?|ft\.?|featuring)\s+',
                        r['artist'] or '', maxsplit=1, flags=re.I)[0]) == normalize(inferred[0])):
                    credit = inferred[0]
                elif collection:
                    credit = 'Various Artists'
                else:
                    credit = r['artist'] or 'Unknown Artist'
            r['label_artist'] = credit
            buckets[normalize(credit)].append(r)
        for _, bucket in sorted(buckets.items()):
            yield bucket


def _exact_groups(rows):
    groups = {}
    for group in _album_groups(rows):
        first = group[0]
        groups[normalize(first['label_artist']), normalize(first['album'])] = group
    return groups


def _ambiguous_labels(keys):
    names = ' / '.join(f'{artist} - {album}' for artist, album in keys)
    print(f'Multiple possible album matches kept separate: {names}', flush=True)


def _paired_groups(rows, allowed, *, announce=False):
    exact = _exact_groups(rows)
    partitions = defaultdict(list)
    for key in exact:
        partitions[allowed.get(key)].append(key)
    for keys in partitions.values():
        def evidence(key):
            return {r['song'] if not r['provisional'] else ((), False) for r in exact[key]}
        groups = defaultdict(list)
        for key, owner in pairing.partitions(keys, evidence, ambiguous=_ambiguous_labels if announce else None).items():
            groups[owner].append(key)
        for labels in groups.values():
            labels.sort()
            from ingest.ownership import cohorts
            for edition in cohorts([r for key in labels for r in exact[key]]):
                yield labels, edition


def _audio_signature(path):
    import ingest.duplicates as mixie_batch_duplicates
    return mixie_batch_duplicates._decoded_signature(path)


def _source_path(row):
    return f"{row['source']}/{row['leaf']}"


def _asset_path(relative, original, plan, digest):
    # ZIPs from Linux can contain both Artwork and artwork. Preserve every
    # original spelling in the purchase, but use one directory spelling in the view.
    files = {normalize(leaf): leaf for leaf in plan['origins']}
    folders = {normalize(parent.as_posix()): parent for leaf in plan['origins']
               for parent in Path(leaf).parents if parent.parts}
    parts = [sort.safe_path_part(part) if part.strip(' .') else 'unnamed-' + _digest(part)
             for part in relative.parts]
    for attempt in range(len(files) + 2):
        parent = Path()
        for part in parts[:-1]:
            proposal = parent / part
            parent = folders.get(normalize(proposal.as_posix()), proposal)
        path = parent/parts[-1]
        key = normalize(path.as_posix())
        collision = files.get(key)
        if collision is not None and plan['payload_hashes'][collision] == digest:
            return None
        if (collision is None and key not in folders
                and all(normalize(p.as_posix()) not in files for p in path.parents)):
            return path.as_posix()
        parts = ['Extras-' + _digest(original + str(attempt)), parts[-1]]
    raise ValueError('Unable to allocate a unique staging path for ' + original)


def _plans(sources, existing, *, reclaim=(), browser=False, rows=None, allowed=None):
    if not browser:
        print(f'Reading local tags from {len(sources)} original download(s)…', flush=True)
    if rows is None:
        rows = _inventory(sources)
    stage = Path(sort.staging_folder)
    taken = {normalize(p.name) for p in stage.iterdir() if p.name not in reclaim} | {normalize(n) for n in existing}
    if browser:
        taken = set()
    else:
        taken.update(normalize(n) for n in sources)
    plans, owners = {}, {}
    legacy_direct = {name for name, record in sources.items()
                     if record.get('album_storage') != 'private' and not record.get('partial_inventory')
                     and not record.get('staging_input')}
    for labels, group in _paired_groups(rows, allowed or {}, announce=allowed is None and not browser):
        sample = min(group, key=lambda r: (r['provisional'], pairing.label_preference(r['label_artist'], r['album']),
                                           not bool(r['credit']), _source_path(r)))
        album, artist = sample['album'], sample['label_artist']
        label = 'Unsorted' if sample.get('unknown') else f'{artist} - {album}'
        name = _name(label, taken, _source_path(sample))
        plan = {'kind': KIND, 'import_name': name, 'album': album, 'artist': artist,
                'tag_grouped': True, 'provisional': all(r['provisional'] for r in group), 'origins': {},
                'tracks': {}, 'payload_hashes': {}, 'transactions': {}}
        if len(labels) > 1:
            plan['album_labels'] = [list(key) for key in labels]
        plans[name] = plan
        used = defaultdict(set)
        unfiled = bool(sample.get('unknown'))
        positions = set()
        if unfiled:
            plan['unfiled'] = {}
        multiple_discs = any(r['disc_folder'] or r['disc'] > 1 for r in group)
        for row in group:
            parent = f"Disc {row['disc']}/" if multiple_discs else ''
            path = row['path']
            origin = _source_path(row)
            if row['source'] in legacy_direct:
                # Older, public purchases with a unique numbered inventory
                # keep their raw source receipt. Ambiguous purchases use the
                # organized working folder and the normal fingerprint pass.
                number = row['position']
                key = row['source'], row['disc'], number
                if not number or key in positions:
                    legacy_direct.discard(row['source'])
                positions.add(key)
            leaf = parent + _name(path.stem, used[parent], origin, suffix=path.suffix.lower())
            if unfiled:
                plan['unfiled'][leaf] = str(Path(origin).parent)
            plan['origins'][leaf] = origin
            plan['payload_hashes'][leaf] = row['digest']
            plan['tracks'][leaf] = [origin]
            owners[row['source'], row['leaf']] = name
            plan['transactions'][row['source']] = sources[row['source']]['transaction_id']
    # An asset belongs to an album only when its closest enclosing branch has
    # exactly one album. Shared material stays in the exact purchase archive.
    for source, record in sources.items():
        branches = defaultdict(set)
        for (origin, leaf), owner in owners.items():
            if origin == source:
                for parent in Path(leaf).parents:
                    branches[parent].add(owner)
        for leaf, digest in sorted(record['payload_hashes'].items()):
            path = Path(leaf)
            if path.suffix.lower() in AUDIO or path.suffix.lower() == '.zip':
                continue
            root = next((p for p in path.parents if p in branches), None)
            if root is None or len(branches[root]) != 1:
                continue
            name, = branches[root]
            plan = plans[name]
            dest = _asset_path(path.relative_to(root), source + '/' + leaf, plan, digest)
            if dest is None:
                continue
            plan['origins'][dest] = f'{source}/{leaf}'
            plan['payload_hashes'][dest] = digest
    for plan in plans.values():
        if len(plan['transactions']) == 1 and not plan['provisional'] and 'album_labels' not in plan:
            source, = plan['transactions']
            if source in legacy_direct and len(plan['tracks']) == sum(
                    Path(leaf).suffix.lower() in AUDIO for leaf in sources[source]['payload_hashes']):
                plan['direct'] = source
    return plans


def checked_plan(name, plan):
    if (not sort._safe_name(name) or name.startswith('.') or plan.get('kind') != KIND
            or plan.get('import_name') != name or not plan.get('tracks')
            or not isinstance(plan.get('transactions'), dict) or not plan['transactions']
            or not all(sort._safe_name(n) and re.fullmatch(r'[0-9a-f]{32}', tx)
                       for n, tx in plan['transactions'].items())
            or ('tag_grouped' in plan and plan['tag_grouped'] is not True)
            or (plan.get('direct') and list(plan['transactions']) != [plan['direct']])
            or ('unfiled' in plan and set(plan['unfiled']) != set(plan['tracks']))
            or set(plan['origins']) != set(plan['payload_hashes'])
            or {k for k in plan['origins'] if Path(k).suffix.lower() in AUDIO} != set(plan['tracks'])):
        raise ValueError('Invalid organized album ownership.')
    sort._validate_payload_manifest(plan['payload_hashes'])
    if 'album_labels' in plan:
        labels = plan['album_labels']
        if (not isinstance(labels, list) or len(labels) < 2
                or any(not isinstance(k, list) or len(k) != 2 or
                       any(not isinstance(v, str) or not v or v != normalize(v) for v in k) for k in labels)
                or len(set(map(tuple, labels))) != len(labels) or list(_album_key(plan)) not in labels):
            raise ValueError('Invalid original staging album labels.')
    proofs = plan.get('fingerprint_copies', {})
    if not isinstance(proofs, dict) or not proofs.keys() <= plan['tracks'].keys():
        raise ValueError('Invalid fingerprint copy inventory.')
    for leaf, proof in proofs.items():
        if (not isinstance(proof, dict) or not sort._is_sha256(proof.get('fingerprint_sha256'))
                or not isinstance(proof.get('sources'), dict)
                or set(proof['sources']) != set(plan['tracks'][leaf])
                or any(not sort._is_sha256(digest) for digest in proof['sources'].values())
                or proof['sources'].get(plan['origins'][leaf]) != plan['payload_hashes'][leaf]):
            raise ValueError('Invalid source-bound fingerprint copy evidence.')
    seen = set()
    for leaf, origin in plan['origins'].items():
        paths = plan['tracks'].get(leaf, [origin])
        if not isinstance(paths, list) or origin not in paths or len(paths) != len(set(paths)):
            raise ValueError('Invalid organized track copies.')
        for path in paths:
            parts = path.split('/')
            if (len(parts) < 2 or any(p in ('', '.', '..') or '\\' in p or '\x00' in p for p in parts)
                    or not sort._safe_name(parts[0]) or parts[0] == name or parts[0] not in plan['transactions']
                    or (leaf in plan['tracks']) != (Path(path).suffix.lower() in AUDIO)
                    or path in seen):
                raise ValueError('Invalid physical album source path.')
            seen.add(path)
    return plan


def provenance(name, *, verify_payload=True):
    if name.startswith('.') or '--mixie-' in name:
        return None
    plan = records().get(name)
    if plan is None:
        return None
    checked_plan(name, plan)
    if verify_payload:
        verify_transactions(plan)
        if sort.file_manifest(Path(sort.staging_folder)/name) != plan['payload_hashes']:
            raise RuntimeError(f'Organized album changed after staging: {name}')
    return plan


def verify_transactions(plan):
    for name, expected in plan['transactions'].items():
        current = sort.staging_provenance(name, verify_payload=False)
        if current is None or current['transaction_id'] != expected:
            raise RuntimeError('Original delivery occurrence changed: ' + name)


def _working_copy(source, target):
    # On filesystems with reflinks the two files share storage until one changes.
    # A filesystem without them gets an independent ordinary file.
    with source.open('rb') as original, target.open('xb') as working:
        try:
            fcntl.ioctl(working, 0x40049409, original.fileno())  # Linux FICLONE
        except OSError as error:
            if error.errno not in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EXDEV, errno.EINVAL,
                                   errno.ENOSYS, errno.EPERM):
                raise
            shutil.copyfileobj(original, working, 1024 * 1024)


def _held(plan):
    identity = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    return staging_db.media() / ('archived-view-' + identity)


def _marker(plan):
    return staging_db.root() / ('verified-' + _held(plan).name)


def compacted(plan):
    """A compact receipt represents only an already verified, rebuildable view."""
    if os.path.lexists(_held(plan)) or os.path.lexists(Path(sort.staging_folder)/plan['import_name']):
        return False
    marker = _marker(plan)
    return not os.path.lexists(marker) and staging_db.read(marker) == {'album': plan['import_name']}


def parked(plan):
    return os.path.lexists(_held(plan)) or compacted(plan)


def check_view(plan):
    """Require every organized file, including artwork, at its recorded source."""
    checked_plan(plan['import_name'], plan)
    verify_transactions(plan)
    if os.path.lexists(Path(sort.staging_folder)/plan['import_name']):
        raise RuntimeError('Album is still in active staging.')
    sources = {n: sort.staging_provenance(n, verify_payload=False) for n in plan['transactions']}
    for name, digest in plan['payload_hashes'].items():
        source, relative = plan['origins'][name].split('/', 1)
        record = sources[source]
        path = sort.delivery_folder(record) / relative
        sort._safe_directory(path.parent)
        if (record['payload_hashes'].get(relative) != digest or path.is_symlink()
                or not path.is_file() or path.stat().st_nlink != 1
                or sort.file_checksum(path).hex() != digest):
            raise RuntimeError('A source file differs from the parked copy.')
    held = _held(plan)
    if sort.file_manifest(held) != plan['payload_hashes']:
        raise RuntimeError('Parked album was edited. Both copies kept.')


def compact_view(plan):
    # Keep the album's identity through a crash before or after the rename.
    check_view(plan)
    held = _held(plan)
    marker = _marker(plan)
    if os.path.lexists(marker):
        raise RuntimeError('Unexpected file at staging marker. Both copies kept.')
    staging_db.write(marker, {'album': plan['import_name']})
    remove_copy(held, plan['payload_hashes'])


def remove_copy(folder, expected):
    """Quarantine on the same volume. Never purge an unexpected file."""
    import mixie_archive_layout as layout
    trash = Path(tempfile.mkdtemp(dir=folder.parent, prefix='.mixie-pending-retire-'))
    moved = trash / 'verified'
    try:
        layout.rename_noreplace(folder, moved)
        sort._sync_directory(folder.parent)
        if sort.file_manifest(moved) != expected:
            raise RuntimeError('Copy changed during cleanup. Keep the recovery directory.')
        for leaf, digest in expected.items():
            path = moved / leaf
            layout.regular(path)
            if sort.file_checksum(path).hex() != digest:
                raise RuntimeError('Copy changed after verification. Remaining files kept.')
            path.unlink()
        for directory, _, _ in os.walk(moved, topdown=False):
            Path(directory).rmdir()
    finally:
        if os.path.lexists(moved) and not os.path.lexists(folder):
            # On a failed recheck or I/O error leave the remaining bytes
            # at the original location for inspection, never in temp trash.
            layout.rename_noreplace(moved, folder)
        if not os.path.lexists(moved):
            trash.rmdir()
            sort._sync_directory(folder.parent)


def park(plan):
    root = Path(sort.staging_folder)
    if compacted(plan):
        return
    active = root/plan['import_name']
    held = _held(plan)
    if os.path.lexists(held):
        if os.path.lexists(active) or sort.file_manifest(held) != plan['payload_hashes']:
            raise RuntimeError('Archived album working folder changed.')
        return
    if sort.file_manifest(active) != plan['payload_hashes']:
        raise RuntimeError('Changed working album retained: ' + active.name)
    staging_db.media(create=True)
    active.rename(held)
    sort._sync_directory(root)
    sort._sync_directory(held.parent)
    compact_view(plan)


def working_folder(plan):
    held = _held(plan)
    return held if os.path.lexists(held) else Path(sort.staging_folder)/plan['import_name']


def _build(plan, sources, *, destination=None, existing_view=None):
    root = Path(sort.staging_folder)
    if destination is None and compacted(plan):
        return
    dest = working_folder(plan) if destination is None else destination
    if os.path.lexists(dest):
        if sort.file_manifest(dest) != plan['payload_hashes']:
            raise RuntimeError(f'Existing album folder differs from its staging record: {dest.name}')
        return
    # Placed beside staging on the same filesystem; an interruption cannot
    # expose a partial album to scan_albums.
    state = _location().parent
    temporary_parent = state if state.stat().st_dev == dest.parent.stat().st_dev else dest.parent
    with tempfile.TemporaryDirectory(dir=temporary_parent, prefix='.mixie-pending-album-') as temp:
        pending = Path(temp) / 'album'
        pending.mkdir()
        for leaf, origin in sorted(plan['origins'].items()):
            name, original = origin.split('/', 1)
            record = sources[name]
            if (record['transaction_id'] != plan['transactions'][name]
                    or record['payload_hashes'].get(original) != plan['payload_hashes'][leaf]):
                raise RuntimeError('Original delivery differs from the album staging plan.')
            source = existing_view / leaf if existing_view is not None else sort.delivery_folder(record) / original
            sort._safe_directory(source.parent)
            if source.is_symlink() or not source.is_file():
                raise ValueError('Album source is no longer a regular file.')
            target = pending / leaf
            target.parent.mkdir(parents=True, exist_ok=True)
            _working_copy(source, target)
        if sort.file_manifest(pending) != plan['payload_hashes']:
            raise RuntimeError('Album copy differs from the original delivery.')
        sort._sync_payload(pending, plan['payload_hashes'])
        if os.path.lexists(dest):
            raise FileExistsError(dest)
        pending.rename(dest)
        sort._sync_directory(dest.parent)


def _source_path_pins(albums):
    """Keep the exact public path required by live raw reviews and archive recovery."""
    import mixie
    import mixie_finalizer as final
    names = {issue.get('import_name') for issue in mixie.load_review_queue()}
    occurrences = set()
    for entry in [*mixie._verified_imports().values(), *mixie.load_completed_reviews().values()]:
        manifest = entry.get('source_manifest') or {}
        name = manifest.get('import_name') or entry.get('import_name')
        proof = manifest.get('provenance') or {}
        if proof.get('kind') == 'staged_import' and proof.get('transaction_id'):
            occurrences.add((name, proof['transaction_id']))
        elif name and (not proof or proof.get('kind') != KIND or proof == albums.get(name)):
            names.add(name)
    state = final._state()
    transactions = [*state['finalized'].values(), *state['completed'].values()]
    if state['active']:
        transactions.append(state['active'])
    for row in transactions:
        for source in row.get('sources', []):
            occurrences.add((source['name'], source['provenance']['transaction_id']))
    for name, plan in albums.items():
        source = plan.get('direct')
        if source and (name in names or parked(plan)):
            occurrences.add((source, plan['transactions'][source]))
    return names, occurrences


def resume_source_moves():
    """Finish one interrupted move of a complete, verified source snapshot."""
    intent = _location().with_name('source-relocation.json')
    if not os.path.lexists(intent):
        return
    if intent.is_symlink() or not intent.is_file():
        raise ValueError('Invalid source relocation journal.')
    move = json.loads(intent.read_bytes())
    name = move['name']
    record = sort.staging_provenance(name, verify_payload=False)
    if (not record or record.get('kind') != 'staged_import'
            or record['transaction_id'] != move['transaction_id']):
        raise RuntimeError('The staged download has changed during its move.')
    old = Path(sort.staging_folder)/name
    dest = sort.original_store(create=True)/name
    present = [p for p in (old, dest) if os.path.lexists(p)]
    if len(present) != 1 or sort.file_manifest(present[0]) != record['payload_hashes']:
        raise RuntimeError('Could not verify the unique source snapshot. The originals were retained.')
    if present[0] == old:
        old.rename(dest)
        sort._sync_directory(old.parent)
        sort._sync_directory(dest.parent)
    if record.get('album_storage') != 'private':
        if staging_db.root() == staging_db.current():
            record = {**record, 'workspace': 1}
        sort._write_staging_provenance(name, {**record, 'album_storage':'private', 'album_organization':True})
    albums = records()
    direct = [plan for plan in albums.values() if plan.get('direct') == name
              and plan['transactions'][name] == record['transaction_id']]
    for plan in direct:
        albums[plan['import_name']] = {k:v for k,v in plan.items() if k != 'direct'}
    if direct:
        _save(albums)
    intent.unlink()
    sort._sync_directory(intent.parent)


def collect_older_sources(staged):
    """Enroll existing, unclaimed downloads without rebinding a review or receipt."""
    root = Path(sort.staging_folder)
    albums = records()
    paths = [p for p in sorted(root.iterdir()) if p.name not in albums and p.is_dir()
             and not p.is_symlink() and sort.has_staging_record(p.name)]
    if not paths:
        return
    protected, occurrences = _source_path_pins(albums)
    for path in paths:
        name = path.name
        if name in protected:
            continue
        try:
            record = sort.staging_provenance(name, verify_payload=False)
            if (not record or record.get('kind') != 'staged_import' or record.get('staging_input')
                    or (name, record['transaction_id']) in occurrences):
                continue
            if record.get('album_storage') == 'private':
                raise RuntimeError('A private source was also found in the public staging folder.')
            sort._verify_provenance_source(record, Path(sort.inbox_folder)/record['source_name'])
            if path.stat().st_dev != sort.original_store(create=True).stat().st_dev:
                raise RuntimeError('The original snapshot is on a different volume. Its album is available in the browser.')
            if sort.file_manifest(path) != record['payload_hashes']:
                raise RuntimeError('The older staged files differ from the original download.')
            if any(sort.file_manifest(root/n) != p['payload_hashes'] for n, p in albums.items()
                   if p.get('direct') == name and p['transactions'][name] == record['transaction_id']):
                raise RuntimeError('An existing working album has been edited.')
        except (OSError, ValueError, RuntimeError) as error:
            staged.defer(f'Older staged download retained: {name} ({error})')
            continue
        intent = _location().with_name('source-relocation.json')
        sort._atomic_json(intent, {'name':name, 'transaction_id':record['transaction_id']})
        resume_source_moves()
        staged.live_sources.add(name)


def _album_key(plan):
    return normalize(plan['artist']), normalize(plan['album'])


def _pinned_albums(albums, issues):
    import mixie
    import mixie_finalizer as final
    import reviewing.questions as questions
    pinned = {issue.get('import_name') for issue in issues
              if mixie._pending_retry_has_user_choices(issue) or issue.get('interpretation')
              or issue.get('decision_history')}
    for issue in issues:
        identity = issue.get('source_fingerprint')
        if sort._is_sha256(identity) and (questions.held_track(identity) or questions.selected_cover(identity)):
            pinned.add(issue.get('import_name'))
    entries = list(mixie._verified_imports().values()) + list(mixie.load_completed_reviews().values())
    entries.extend(row['import_receipt'] for row in final._state()['finalized'].values())
    for entry in entries:
        manifest = entry.get('source_manifest') or {}
        name = manifest.get('import_name') or entry.get('import_name')
        if name in albums and (not manifest.get('provenance') or manifest['provenance'] == albums[name]):
            pinned.add(name)
        elif name and (manifest.get('provenance') or {}).get('kind') != KIND:
            # A pre-organization receipt can still refer to a direct raw delivery.
            previous = manifest.get('provenance') or {}
            if not previous.get('transaction_id') or any(
                    plan.get('direct') == name and plan['transactions'][name] == previous['transaction_id']
                    for plan in albums.values()):
                pinned.add(name)
    return pinned


def _audio_origins(plan):
    return {path for copies in plan['tracks'].values() for path in copies}


def _has_new_occurrence(plan, sources):
    return any(src in sources and sources[src]['transaction_id'] != tx
               for src, tx in plan['transactions'].items())


def _verify_replaced_download(plan, sources):
    """A new occurrence starts with fresh tracks, never old matches or approvals."""
    for leaf, path in plan['origins'].items():
        source, member = path.split('/', 1)
        if sources[source]['payload_hashes'].get(member) != plan['payload_hashes'][leaf]:
            raise ValueError(f'The current download cannot reproduce the previous working file: {path}')
    for leaf, copies in plan['tracks'].items():
        previous_hashes = plan.get('fingerprint_copies', {}).get(leaf, {}).get('sources', {})
        for path in copies:
            source, member = path.split('/', 1)
            digest = sources[source]['payload_hashes'].get(member)
            if digest is None or (path in previous_hashes and digest != previous_hashes[path]):
                raise ValueError(f'A previously claimed original is missing or has changed: {path}')


def _label_neighbours(albums, fresh_rows, sources):
    """Consider every plausible label, including ones whose working paths are pinned."""
    owners = defaultdict(set)
    labels_by_name = {}
    for name, plan in albums.items():
        keys = {tuple(k) for k in plan.get('album_labels', [_album_key(plan)])}
        labels_by_name[name] = keys
        for key in keys:
            owners[key].add(name)
    fresh_groups = _exact_groups(fresh_rows)

    @lru_cache(maxsize=None)
    def saved_songs(name):
        plan = albums[name]
        keys = labels_by_name[name]
        result = defaultdict(set)
        for origin in _audio_origins(plan):
            source, member = origin.split('/', 1)
            record = sources.get(source)
            metadata = {}
            if record and member in record['payload_hashes']:
                path = sort.delivery_folder(record) / member
                try:
                    sort._safe_directory(path.parent)
                    if path.is_file() and not path.is_symlink():
                        metadata = tag.read_track_metadata(path) or {}
                except (MutagenError, ValueError, OSError):
                    pass
            key = (normalize(_field(metadata, 'album_artist') or _field(metadata, 'artist')),
                   normalize(_field(metadata, 'album')))
            song = pairing.song(metadata) if key[1] and not plan['provisional'] else ((), False)
            # An inherited album artist can have no direct equivalent in the file.
            # Account for that file conservatively when applying the single rule.
            for label in ({key} if key in keys else keys):
                result[label].add(song)
        return result

    def evidence(key):
        songs = {r['song'] if not r['provisional'] else ((), False) for r in fresh_groups.get(key, ())}
        for name in owners.get(key, ()):
            songs.update(saved_songs(name)[key])
        return songs

    partition = pairing.partitions(owners.keys() | fresh_groups.keys(), evidence, ambiguous=_ambiguous_labels)
    neighbours = defaultdict(set)
    for key, group in partition.items():
        neighbours[group].add(key)
    related = set()
    for keys in neighbours.values():
        names = {name for key in keys for name in owners.get(key, ())}
        if len(names) > 1 or not keys.isdisjoint(fresh_groups):
            related.update(names)
    # A new competing duet or spelling can disambiguate an earlier pairing
    # differently. Rebuild it from the individual original tags in that case.
    related.update(name for name, keys in labels_by_name.items() if len({partition[k] for k in keys}) > 1)
    return related, partition


def _same_group(previous, proposed):
    if previous == proposed:
        return True
    if not any(len(paths) > 1 for paths in previous['tracks'].values()):
        return False
    # A candidate that remains separate after checking the tags keeps its
    # existing fingerprinted representatives, proofs and working directory.
    track_fields = {'tracks', 'origins', 'payload_hashes', 'fingerprint_copies'}
    def layout(plan):
        assets = {leaf: (source, plan['payload_hashes'][leaf]) for leaf, source in plan['origins'].items()
                  if leaf not in plan['tracks']}
        return {k:v for k,v in plan.items() if k not in track_fields}, _audio_origins(plan), assets
    return layout(previous) == layout(proposed)


def _stage_change(albums, fresh, sources, staged):
    """Reopen only the affected albums, including splits already in the index.

    A mixed purchase can also own a completely unrelated album with a saved
    approval. Select original members by their existing claims, so regrouping
    one album never changes the other one's receipt or working folder.
    """
    if not albums:
        return {}, _plans(fresh, {}) if fresh else {}, []
    families = defaultdict(list)
    for name, plan in albums.items():
        families[_album_key(plan)].append(name)
    wanted = {key for key, family in families.items() if len(family) > 1}
    wanted.update(_album_key(plan) for plan in albums.values() if _has_new_occurrence(plan, sources))
    fresh_rows = _inventory(fresh) if fresh else []
    if fresh_rows:
        titles = {normalize(r['album']) for r in fresh_rows}
        wanted.update(key for key in families if key[1] in titles)
    related, partition = _label_neighbours(albums, fresh_rows, sources)
    related.update(name for key in wanted for name in families.get(key, ()))
    if not related:
        return {}, _plans(fresh, albums, rows=fresh_rows, allowed=partition) if fresh else {}, []
    import mixie
    issues = mixie.load_review_queue()
    pinned = _pinned_albums(albums, issues)
    old, selected = {}, defaultdict(set)
    verified_sources = set()
    for name in sorted(related):
        plan = albums[name]
        if parked(plan):
            continue
        if name in pinned or (plan.get('direct') and plan['direct'] in pinned):
            print(f'Keeping the existing working path for a saved decision or import receipt: {name}', flush=True)
            continue
        try:
            for source in plan['transactions']:
                record = sources.get(source)
                if record is None:
                    raise ValueError(f'Original download is unavailable: {source}')
                if source not in verified_sources:
                    if sort.file_manifest(sort.delivery_folder(record)) != record['payload_hashes']:
                        raise ValueError('Original download has changed.')
                    verified_sources.add(source)
            if _has_new_occurrence(plan, sources):
                _verify_replaced_download(plan, sources)
            active = Path(sort.staging_folder)/name
            if os.path.lexists(active) and sort.file_manifest(active) != plan['payload_hashes']:
                raise ValueError('Working files have been edited.')
        except (ValueError, OSError, RuntimeError) as error:
            staged.defer(f'Album regrouping deferred for {name}: {error}')
            continue
        old[name] = plan
    # A saved or edited sibling may already own one of these paths under the
    # current occurrence. Do not issue a second claim or take over its review.
    claims = {name: _audio_origins(plan) for name, plan in old.items()}
    retained = albums.keys() - old.keys()
    while retained and old:
        reserved = set()
        for name in retained:
            plan = albums[name]
            for origin in _audio_origins(plan):
                src = origin.split('/', 1)[0]
                if src in sources and plan['transactions'][src] == sources[src]['transaction_id']:
                    reserved.add(origin)
        retained = {name for name in old if not claims[name].isdisjoint(reserved)}
        for name in retained:
            staged.defer(f'Regrouping {name} deferred: another retained album uses the same original track.')
            del old[name]
    if not old and not fresh:
        return {}, {}, []
    for name, plan in old.items():
        for origin in claims[name].union(plan['origins'].values()):
            source, leaf = origin.split('/', 1)
            selected[source].add(leaf)
    inputs = dict(fresh)
    for source, leaves in selected.items():
        if source in fresh and not fresh[source].get('partial_inventory'):
            continue  # Keep the entire new download, including newly added tracks and albums.
        if source in fresh:
            leaves.update(fresh[source]['payload_hashes'])
        record = sources[source]
        original = record['payload_hashes']
        if all(leaf in leaves for leaf in original if Path(leaf).suffix.lower() in AUDIO):
            inputs[source] = record
        else:
            inputs[source] = {**record, 'partial_inventory': True,
                              'payload_hashes': {leaf: original[leaf] for leaf in leaves}}
    remaining = {name:p for name,p in albums.items() if name not in old}
    added = _plans(inputs, remaining, reclaim=old, allowed=partition)
    expected = {src + '/' + leaf for src, record in inputs.items() for leaf in record['payload_hashes']
                if Path(leaf).suffix.lower() in AUDIO}
    claims = [origin for plan in added.values() for copies in plan['tracks'].values() for origin in copies]
    if len(claims) != len(expected) or set(claims) != expected:
        raise RuntimeError('Regrouped albums do not account for every original track exactly once.')
    # Keep untouched plans (including receipts and directory timestamps) out of the journal.
    unchanged = {name for name in old.keys() & added.keys() if _same_group(old[name], added[name])}
    for name in unchanged:
        del old[name], added[name]
    return old, added, [issue for issue in issues if issue.get('import_name') in old]


def _regroup_reviews(previous, old, added, *, carry_duplicate_fields=False, merged_fields=None,
                     review_evidence_current=False, copy_redirects=None, selected_cover=None):
    """Carry live review work to the new track groups; retain the original diagnostics."""
    if not previous:
        return
    import mixie
    claimed = set()
    for issue in previous:
        name = issue['import_name']
        for relative in issue['tracks']:
            leaf = Path(relative).relative_to(name).as_posix()
            claimed.update(old[name]['tracks'][leaf])
    new = []
    seen = set()
    for (name, _), album in tag.group_staged_albums(_restaging=True).items():
        if name not in added:
            continue
        issue = mixie._album_issue(album)
        tracks = added[name]['tracks']
        copies = {p for relative in issue['tracks'] for p in tracks[Path(relative).relative_to(name).as_posix()]}
        if copies & claimed:
            seen.update(copies)
            issue['tracks'].sort()
            issue.update(status='needs_review', reason='Staging combined the original downloads. Recheck this album.')
            if carry_duplicate_fields:
                prior, = previous
                if name != prior['import_name'] or not set(issue['tracks']) <= set(prior['tracks']):
                    raise RuntimeError('Saved edits do not belong to this regrouped album.')
                for relative in issue['tracks']:
                    leaf = Path(relative).relative_to(name).as_posix()
                    if old[name]['payload_hashes'][leaf] != added[name]['payload_hashes'][leaf]:
                        raise RuntimeError('A track with saved edits changed during regrouping.')
                edits = merged_fields if merged_fields is not None else prior.get('tag_edits') or {}
                if not set(edits.get('tracks') or {}) <= set(issue['tracks']):
                    raise RuntimeError('A saved edit belongs to a removed copy.')
                if edits:
                    issue['tag_edits'] = edits
                if selected_cover is not None:
                    mixie._review_artwork_snapshot(selected_cover)
                    issue['artwork_decision'] = selected_cover
                for field in ('manual_fields', 'review_disc_totals'):
                    if prior.get(field):
                        issue[field] = prior[field]
                issue.update(source_fingerprint=mixie.review_fingerprint(issue), review_status='needs_review')
                details = prior.get('details') or {}
                if review_evidence_current and details.get('source_fingerprint') in (None, prior.get('source_fingerprint')):
                    # Individual auditions still describe these byte-identical files. Album-wide
                    # verdicts, proposals and numbering certificates belong to the old inventory.
                    rows = {row['path']:row for row in details.get('tracks', ()) if row.get('path')}
                    kept = {path:dict(rows[path]) for path in issue['tracks'] if path in rows}
                    for removed, winner in (copy_redirects or {}).items():
                        if winner not in issue['tracks'] or removed not in prior['tracks']:
                            raise ValueError('Invalid verified duplicate mapping.')
                        earlier = rows.get(removed, {})
                        if earlier.get('review_reason'):
                            current = kept.setdefault(winner, {'path':winner})
                            reasons = dict.fromkeys(filter(None, (current.get('review_reason'), earlier['review_reason'])))
                            current['review_reason'] = ' / '.join(reasons)
                            choices = list((current.get('assessment') or {}).get('candidates', ()))
                            choices.extend(c for c in (earlier.get('assessment') or {}).get('candidates', ()) if c not in choices)
                            current['assessment'] = {'candidates':choices}
                    for winner in set((copy_redirects or {}).values()):
                        evidence = rows.get(winner) or {}
                        existing = evidence.get('existing') or {}
                        titles, artists = existing.get('title') or [], existing.get('artist') or []
                        if len(titles)==len(artists)==1 and not (kept.get(winner) or {}).get('review_reason'):
                            import mixie_recording_tags as labels
                            proposed = labels.supported_labels(evidence, titles[0], artists[0], issue['album'])
                            if proposed:
                                for key, before in (('title', titles[0]), ('artist', artists[0])):
                                    value = proposed.get(key)
                                    if isinstance(value, str) and value and value != before:
                                        edited = issue.setdefault('tag_edits', {}).setdefault('tracks', {}).setdefault(winner, {})
                                        edited.setdefault(key, value)
                    kept = list(kept.values())
                    candidates = [{k: row[k] for k in ('release_id','title','country','date','artist-credit-phrase',
                                  'tracklist','tracklist_complete') if k in row} for row in details.get('releases', ())]
                    if kept or candidates:
                        issue['details'] = dict(kind='recording_review', tracks=kept, releases=candidates,
                                                source_fingerprint=issue['source_fingerprint'])
                issue['reason'] = 'Duplicate copies grouped. Check the remaining tracks and apply the album.' 
            new.append(issue)
    if not claimed <= seen:
        raise RuntimeError('Regrouped review does not cover the previous original tracks.')
    current = mixie.load_review_queue()
    unaffected = [i for i in current if i not in previous and i not in new]
    if any(i.get('import_name') in old.keys() | added.keys() for i in unaffected):
        raise RuntimeError('A saved review changed during regrouping. The previous working copies were retained.')
    import reviewing.session as mixie_review_session
    if mixie_review_session.fresh.get():
        mixie.save_review_queue(unaffected + new)
        return
    history_path = mixie._state_path('.retired_reviews.json')
    history = json.loads(history_path.read_bytes()) if history_path.exists() else {'version': 1, 'issues': []}
    if history.get('version') != 1 or not isinstance(history.get('issues'), list):
        raise ValueError('Invalid previous review history.')
    missing = [i for i in previous if i not in history['issues']]
    if missing:
        history['issues'].extend(missing)
        mixie._write_state(history_path, history)
    mixie.save_review_queue(unaffected + new)


def _missing_removed_original(plan, updated, sources):
    for leaf in plan['tracks'].keys() - updated['tracks'].keys():
        name, original = plan['origins'][leaf].split('/', 1)
        path = sort.delivery_folder(sources[name]) / original
        try:
            sort._safe_directory(path.parent)
            if path.is_symlink() or not path.is_file() or sort.file_checksum(path).hex() != plan['payload_hashes'][leaf]:
                return True
        except (OSError, ValueError):
            return True
    return False


def _finish_replan():
    intent = _location().with_name('album-replacement.json')
    if not os.path.lexists(intent):
        return
    if intent.is_symlink() or not intent.is_file():
        raise ValueError('Unsafe album replacement journal.')
    change = json.loads(intent.read_bytes())
    current = records()
    old, added = change['old'], change['added']
    for group in (old, added):
        for name, plan in group.items():
            checked_plan(name, plan)
    for plan in added.values():
        verify_transactions(plan)
    for name, plan in old.items():
        if current.get(name) not in (plan, added.get(name)):
            raise RuntimeError('Album index changed during restaging.')
        active = Path(sort.staging_folder)/name
        if os.path.lexists(active) and (name not in added or plan['payload_hashes'] != added[name]['payload_hashes']):
            payload = sort.file_manifest(active)
            if current.get(name) == added.get(name) and name in added and payload == added[name]['payload_hashes']:
                continue  # Publication finished before an interrupted review or retirement step.
            if payload != plan['payload_hashes']:
                raise RuntimeError('Changed working copy retained during restaging: ' + name)
            # Only a reproducible, byte-verified working copy moves. All source
            # downloads and their committed snapshots remain in their normal places.
            destination = staging_db.media()/('superseded-' + _held(plan).name)
            if os.path.lexists(destination):
                raise RuntimeError('Concurrent working folder replacement: ' + name)
            staging_db.media(create=True)
            active.rename(destination)
            sort._sync_directory(active.parent)
            sort._sync_directory(destination.parent)
    current = {n:p for n,p in current.items() if n not in old}
    _save({**current, **added})
    inputs = {source:sort.staging_provenance(source, verify_payload=False)
              for plan in added.values() for source in plan['transactions']}
    representatives = change.get('representatives_only') is True
    for name, plan in added.items():
        if representatives:
            previous = old[name]
            if any(previous['payload_hashes'].get(leaf) != sha for leaf,sha in plan['payload_hashes'].items()):
                raise ValueError('A representative changed since its source album was verified.')
            held = staging_db.media()/('superseded-' + _held(previous).name)
            _build(plan, inputs, existing_view=held)
        else:
            _build(plan, inputs)
    _regroup_reviews(change.get('reviews', []), old, added,
                     carry_duplicate_fields=change.get('carry_duplicate_fields') is True,
                     merged_fields=change.get('merged_fields'),
                     review_evidence_current=change.get('review_evidence_current') is True,
                     copy_redirects=change.get('copy_redirects'), selected_cover=change.get('selected_cover'))
    for plan in old.values():
        held = staging_db.media()/('superseded-' + _held(plan).name)
        if os.path.lexists(held):
            if sort.file_manifest(held) != plan['payload_hashes']:
                raise RuntimeError('Superseded staging copy changed.')
            if representatives and _missing_removed_original(plan, added[plan['import_name']], inputs):
                # The staged copy may be the last remaining original encoding. Preserve it
                # outside the active album list even after the representative is published.
                import mixie_archive_layout as layout
                area = sort._safe_directory(Path(sort.script_folder) / constants.backup_folder_name /
                                            'Recovery', create=True)
                recovery = area / ('prior-copies-' + _held(plan).name)
                if recovery.exists():
                    if sort.file_manifest(recovery) != plan['payload_hashes']:
                        raise RuntimeError('A preserved duplicate source changed.')
                else:
                    layout.rename_noreplace(held, recovery)
                    sort._sync_directory(recovery.parent)
                    sort._sync_directory(held.parent)
                    continue
            # Retire by rename so a crash during recursive removal cannot
            # leave a partial directory under the journal's pinned name.
            with tempfile.TemporaryDirectory(dir=held.parent, prefix='retired-') as tmp:
                held.rename(Path(tmp)/'album')
    intent.unlink()
    sort._sync_directory(intent.parent)


def organize(staged, *, adopt_unmanaged=False):
    """Called under the staging lock; the durable plan precedes any publication."""
    root = Path(sort.staging_folder)
    _finish_replan()
    import ingest.discovery as mixie_live_staging
    albums, available, checked = mixie_live_staging.active(staged, adopt_unmanaged=adopt_unmanaged)
    sources = {}
    private = sort.original_store()
    snapshots = [p for name in available for p in (root/name, private/name)
                 if p.is_dir() and not p.is_symlink()]
    for p in sorted(snapshots):
        if p.parent == private or '--mixie-' in p.name or p.name in staged.live_sources:
            try:
                record = sort.staging_provenance(p.name, verify_payload=False)
                if record and record.get('album_organization') and sort.delivery_folder(record) == p:
                    sources[p.name] = record
            except (ValueError, OSError, RuntimeError) as error:
                staged.defer(f'Original delivery {p.name} deferred: {error}')
    known = {(n, tx) for plan in albums.values() for n, tx in plan['transactions'].items()}
    fresh = {n: s for n, s in sources.items()
             if n in staged.live_sources and (n, s['transaction_id']) not in known}
    if staged.live_sources:
        # A still-present artist folder or ZIP can contain both an already staged
        # album and one that was cleared on a previous run. Admit its other tracks too.
        for name in (staged.live_sources & sources.keys()) - fresh.keys():
            source = sources[name]
            owned = {origin.split('/',1)[1] for plan in albums.values()
                     if plan['transactions'].get(name) == source['transaction_id']
                     for copies in plan['tracks'].values() for origin in copies if origin.startswith(name+'/')}
            remaining = {p:h for p,h in source['payload_hashes'].items() if p not in owned}
            if any(Path(p).suffix.lower() in AUDIO for p in remaining):
                fresh[name] = {**source, 'payload_hashes':remaining, 'partial_inventory':True}
    for name, record in list(fresh.items()):
        try:
            if sort.file_manifest(sort.delivery_folder(record)) != sources[name]['payload_hashes']:
                raise ValueError('Staged files differ from the original delivery record.')
        except (ValueError, OSError, RuntimeError) as error:
            staged.defer(f'Original delivery {name} deferred: {error}')
            del fresh[name]
    old, proposed, reviews = _stage_change(albums, fresh, sources, staged)
    if proposed or old:
        for name, plan in proposed.items():
            checked_plan(name, plan)
        if old:
            intent = _location().with_name('album-replacement.json')
            sort._atomic_json(intent, {'old': old, 'added': proposed, 'reviews': reviews})
            _finish_replan()
            albums = records()
            refreshed = sum(_has_new_occurrence(plan, sources) for plan in old.values())
            if refreshed:
                print(f'Rebuilt {refreshed} stale album record(s) from verified current downloads.')
        else:
            albums.update(proposed)
            _save(albums)
        for name, plan in proposed.items():
            if plan.get('album_labels') and plan['album_labels'] != old.get(name, {}).get('album_labels'):
                print(f"Paired {len(plan['album_labels'])} local album labels in {name} "
                      f"({len(plan['tracks'])} staged tracks).", flush=True)
    order = sorted(albums.values(), key=lambda r: (normalize(r['album']), normalize(r['artist']), r['import_name']))
    for plan in order:
        if plan['import_name'] in checked and plan['import_name'] not in proposed:
            continue
        if (not os.path.lexists(root/plan['import_name'])
                and not set(plan['transactions']) <= staged.live_sources
                and plan['import_name'] not in proposed):
            continue
        if all(n in sources and sources[n]['transaction_id'] == tx for n, tx in plan['transactions'].items()):
            try:
                _build(plan, sources)
            except (OSError, ValueError, RuntimeError) as error:
                staged.defer(f"Album staging deferred for {plan['import_name']}: {error}")
    mixie_live_staging.shelve_published(staged, albums)
    if sources:
        visible = [p for p in order if (root/p['import_name']).is_dir() and not (root/p['import_name']).is_symlink()]
        tracks = sum(len(p['tracks']) for p in visible)
        copies = sum(len(v) - 1 for p in visible for v in p['tracks'].values())
        print(f'Offline staging: {len(visible)} album folders, {tracks} staged tracks, '
              f'{copies} duplicate copies already grouped by an earlier pass. Fingerprinting runs in Auto-Ingest.')


def _browser_area():
    return sort._safe_directory(Path(sort.script_folder) / '.mixie_state' / 'album-browser', missing_ok=True)


def browser_alias(path):
    return path.is_symlink() and os.readlink(path) == os.path.relpath(_browser_area()/'current', path.parent)


def _prune_browser(area, keep=()):
    if not area.exists():
        return
    for item in sorted(area.iterdir()):
        if item in keep or item.is_symlink() or not item.is_dir():
            continue
        match = re.fullmatch(r'(index|review)-([a-f0-9]{64})', item.name)
        if not match:
            continue
        kind, digest = match.groups()
        if kind == 'index':
            children = list(item.iterdir())
            if not all(p.is_symlink() for p in children):
                continue
            content = {p.name:os.readlink(p) for p in children}
        else:
            receipt = area/('plan-' + digest + '.json')
            if not receipt.is_file() or receipt.is_symlink():
                continue
            content = json.loads(receipt.read_bytes())
            if sort.file_manifest(item) != content['payload_hashes']:
                continue  # Keep a working copy edited through Dolphin.
        if hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest() != digest:
            continue
        with tempfile.TemporaryDirectory(dir=area, prefix='retired-') as tmp:
            item.rename(Path(tmp)/'copy')
        if kind == 'review':
            receipt.unlink()


def update_browser(staged=None, *, existing_only=False):
    # A browsable copy is never an input to identification or a cleanup proof.
    try:
        if existing_only and not (_browser_area()/'current').is_symlink():
            return None
        return refresh_browser(staged)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f'Album browser could not update: {error}. The ingest worklist remains available.')
        return None


def _browser_aliases(root, pointer):
    target = os.path.relpath(pointer, root)
    return [p for p in root.iterdir() if p.is_symlink() and os.readlink(p) == target]


def refresh_browser(staged=None):
    """Show earlier review-bound downloads alongside current albums without changing their paths."""
    root = sort._safe_directory(sort.staging_folder, missing_ok=True)
    if not root.exists():
        return None
    area = _browser_area()
    pointer = area / 'current'
    aliases = _browser_aliases(root, pointer)
    plans = records()
    active = {n:p for n,p in plans.items() if (root/n).is_dir() and not (root/n).is_symlink()}
    covered = {n for p in plans.values() for n in p['transactions']}
    earlier = {}
    retained = []
    for path in sorted(root.iterdir()):
        if path.name == staging_db.WORK or path.name in plans or path.is_symlink() or not path.is_dir():
            continue
        retained.append(path.name)
        if path.name in covered:
            continue
        try:
            record = sort.staging_provenance(path.name)
            if record and record.get('kind') == 'staged_import' and sort.delivery_folder(record) == path:
                earlier[path.name] = record
        except (OSError, ValueError, RuntimeError) as error:
            if staged is not None:
                staged.defer(f'Existing album view unavailable for {path.name}: {error}')
    if not retained:
        for alias in aliases:
            alias.unlink()
        if aliases:
            sort._sync_directory(root)
        if pointer.is_symlink() and re.fullmatch(r'index-[0-9a-f]{64}', os.readlink(pointer)):
            pointer.unlink()
        _prune_browser(area)
        return None
    sort._safe_directory(area, create=True)
    if os.path.lexists(pointer) and not pointer.is_symlink():
        raise ValueError('An unrelated file occupies the album browser pointer.')
    # The independent copies for pending reviews keep a stable location. The small
    # directory listing is a separate generation so no partial tree is published.
    links = {name: root/name for name in active}
    used = {normalize(n) for n in links}
    preview = _plans(earlier, {}, browser=True) if earlier else {}
    for name, plan in preview.items():
        digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        dest = area / ('review-' + digest)
        _build(plan, earlier, destination=dest)
        receipt = area/('plan-' + digest + '.json')
        if not os.path.lexists(receipt):
            sort._atomic_json(receipt, plan)
        label = name if normalize(name) not in used else name + ' [existing review]'
        links[_name(label, used, digest)] = dest
    if not links:
        for alias in aliases:
            alias.unlink()
        if aliases:
            sort._sync_directory(root)
        if pointer.is_symlink() and re.fullmatch(r'index-[0-9a-f]{64}', os.readlink(pointer)):
            pointer.unlink()
        _prune_browser(area)
        return None
    mapping = {n:os.path.relpath(p, area/'index') for n,p in links.items()}
    revision = hashlib.sha256(json.dumps(mapping, sort_keys=True).encode()).hexdigest()
    index = area/('index-' + revision)
    if not os.path.lexists(index):
        with tempfile.TemporaryDirectory(dir=area, prefix='publish-') as tmp:
            generated = Path(tmp)/'index'
            generated.mkdir()
            for name, target in mapping.items():
                (generated/name).symlink_to(target, target_is_directory=True)
            sort._sync_directory(generated)
            generated.rename(index)
    sort._safe_directory(index)
    if ({p.name for p in index.iterdir()} != set(mapping) or
            any(not (index/n).is_symlink() or os.readlink(index/n) != v for n,v in mapping.items())):
        raise ValueError('An existing album browser index has been edited.')
    if not pointer.is_symlink() or os.readlink(pointer) != index.name:
        with tempfile.TemporaryDirectory(dir=area, prefix='pointer-') as tmp:
            replacement = Path(tmp)/'current'
            replacement.symlink_to(index.name, target_is_directory=True)
            os.replace(replacement, pointer)
            sort._sync_directory(area)
    if aliases:
        alias = aliases[0]
    else:
        name = _name('Albums', {normalize(p.name) for p in root.iterdir()}, 'mixie-browse')
        alias = root/name
        alias.symlink_to(os.path.relpath(pointer, root), target_is_directory=True)
        sort._sync_directory(root)
    _prune_browser(area, {index, *links.values()})
    if staged is not None:
        print(f'{len(retained)} earlier source folder(s) kept at their original paths. Browse albums together in {alias}.')
    return alias


def retire(plans):
    """Remove only reverified derived copies. Never touch a delivery here."""
    plans = list(plans)
    if not plans:
        return
    saved = records()
    for plan in plans:
        name = plan['import_name']
        if saved.get(name) != plan:
            raise RuntimeError('Album staging record changed during cleanup.')
        folder = working_folder(plan)
        if os.path.lexists(folder):
            if sort.file_manifest(folder) != plan['payload_hashes']:
                raise RuntimeError('Edited staged album retained: ' + name)
            with tempfile.TemporaryDirectory(dir=_location().parent, prefix='retired-') as temp:
                folder.rename(Path(temp)/'album')
                sort._sync_directory(folder.parent)
        del saved[name]
    _save(saved)
    clear_markers(plans)


def clear_markers(plans):
    for plan in plans:
        marker = _marker(plan)
        if staging_db.read(marker) is not None:
            staging_db.clear_marker(marker.name)
