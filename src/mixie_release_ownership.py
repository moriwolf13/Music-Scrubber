"""Identify the same recording across a one-song single and a real album."""
from collections import defaultdict
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import subprocess
import unicodedata

from mutagen import MutagenError
import constants
import mixie_album_purchase as purchase
import mixie_staging as stage
import sort
import tag


def words(text):
    text=unicodedata.normalize('NFKC',str(text)).casefold()
    return ''.join(c for c in text if c.isalnum())


def song(row):
    titles=row.get('title') or ()
    artists=row.get('artist') or ()
    if len(titles)!=1 or not artists:
        return None
    from mixie_versions import effective_title
    title, conflict = effective_title(row)
    if conflict:
        return None
    return words(title),words(' & '.join(artists))


def single(album):
    rows=album['tracks']
    if not rows:
        return False
    identities={song(r) for r in rows}
    if None in identities or len(identities)!=1:
        return False
    title,_=next(iter(identities))
    bare=stage.pairing.SINGLE.sub('',album['album'])
    return bool(title and words(bare)==title)


def same_audio(left,right):
    paths=[Path(left).absolute(),Path(right).absolute()]
    try:
        before=[]
        for p in paths:
            sort._safe_directory(p.parent)
            if p.is_symlink() or not p.is_file():
                return False
            before.append(p.stat())
        proof=purchase.same_recording_bytes(*paths)
        after=[p.stat() for p in paths]
        return proof and all((a.st_dev,a.st_ino,a.st_size,a.st_mtime_ns,a.st_ctime_ns)==
                             (b.st_dev,b.st_ino,b.st_size,b.st_mtime_ns,b.st_ctime_ns) for a,b in zip(before,after))
    except (OSError,RuntimeError,ValueError,MutagenError,subprocess.SubprocessError):
        return False


def fold_staged(albums, issues):
    plans=stage.records()
    groups={k:a for k,a in albums.items() if a.get('organized') and k[0] in plans}
    singles=[k for k,a in groups.items() if single(a)]
    if not singles:
        return False
    owners=defaultdict(list)
    for key,album in groups.items():
        if key in singles or len({song(r) for r in album['tracks']}) < 2:
            continue
        for row in album['tracks']:
            owners[song(row)].append((key,row))
    if not any(song(groups[k]['tracks'][0]) in owners for k in singles):
        return False
    pins=stage._pinned_albums(plans,issues)
    changed=False
    for key in singles:
        name=key[0]
        if name in pins or plans[name].get('direct') or plans[name].get('unfiled'):
            continue
        rows=groups[key]['tracks']
        matches=[(k,r) for k,r in owners[song(rows[0])] if k[0] not in pins and
                 not plans[k[0]].get('direct') and not plans[k[0]].get('unfiled') and
                 all(same_audio(s['path'],r['path']) for s in rows)]
        if not matches:
            continue
        # Only the single's source ownership moves. Every full edition keeps
        # its own recording and goes through its own edition identification.
        owner,target=min(matches,key=lambda pair:(str(pair[0]),str(pair[1]['path'])))
        parent=owner[0]
        if name==parent:
            continue
        with sort._staging_lock():
            current=stage.records()
            old={n:current[n] for n in (name,parent)}
            if any(sort.file_manifest(Path(tag.staging_folder)/n)!=p['payload_hashes'] for n,p in old.items()):
                continue
            source,main=old[name],deepcopy(old[parent])
            if set(source['tracks']) != {Path(s['path']).relative_to(Path(tag.staging_folder)/name).as_posix() for s in rows}:
                continue
            leaf=Path(target['path']).relative_to(Path(tag.staging_folder)/parent).as_posix()
            if any(s in main['transactions'] and main['transactions'][s]!=v for s,v in source['transactions'].items()):
                continue
            main['transactions'].update(source['transactions'])
            origins=set(main['tracks'][leaf])
            for members in source['tracks'].values():
                origins.update(members)
            proofs={}
            for origin in sorted(origins):
                n,p=origin.split('/',1)
                record=sort.staging_provenance(n,verify_payload=False)
                if not record or record['transaction_id']!=main['transactions'][n]:
                    raise ValueError('Original delivery changed during single consolidation.')
                proofs[origin]=record['payload_hashes'][p]
            # Prior aliases already have source-bound proofs. New pairs passed full audio equality.
            import audio
            inspection,error=audio.inspect_audio(Path(target['path']))
            if error or not inspection:
                continue
            main['tracks'][leaf]=sorted(origins)
            main.setdefault('fingerprint_copies',{})[leaf]=dict(
                fingerprint_sha256=hashlib.sha256(inspection['fingerprint'].encode()).hexdigest(),sources=proofs)
            stage.checked_plan(parent,main)
            intent=stage._location().with_name('album-replacement.json')
            if os.path.lexists(intent):
                raise RuntimeError('A recording consolidation is already in progress.')
            sort._atomic_json(intent,dict(old=old,added={parent:main},
                reviews=[i for i in issues if i.get('import_name') in old]))
            stage._finish_replan()
            changed=True
            print(f'Grouped {name} with album track {parent}/{leaf} before online lookup.',flush=True)
    return changed


def library_albums():
    root=Path(sort.music_library_folder)
    grouped=defaultdict(list)
    if root.is_dir() and not root.is_symlink():
        for p in tag._scan_music_paths(root):
            rel=p.relative_to(root)
            if len(rel.parts)>=3 and not any(x.startswith('.') for x in rel.parts) and not p.is_symlink():
                grouped[root.joinpath(*rel.parts[:2])].append(p)
    return grouped


@lru_cache(maxsize=16384)
def _library_song(path, revision):
    return song(tag.read_track_metadata(path) or {})


def matching_tracks(album,grouped):
    rows=album['tracks']
    if not single(album):
        return []
    name=song(rows[0])
    matches=[]
    for folder,files in grouped.items():
        if len(files)<2 or stage.pairing.SINGLE.search(folder.name):
            continue
        for p in files:
            try:
                st=p.stat()
                identity=_library_song(p,(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns))
            except (OSError,ValueError,MutagenError):
                continue
            if identity==name and all(same_audio(s['path'],p) for s in rows):
                matches.append((folder,p))
    return matches


def owned_receipt(service, album):
    if len(album['tracks'])!=1 or not single(album):
        return None
    candidates=matching_tracks(album,library_albums())
    if not candidates:
        return None
    # The same recording can legitimately appear on two full editions. Both stay.
    folder,target=sorted(candidates)[0]
    covers=[p for p in folder.iterdir() if p.stem.casefold() in ('cover','front','folder') and
            p.suffix.casefold() in ('.png','.jpg','.jpeg') and p.is_file() and not p.is_symlink()]
    if not covers:
        return None
    issue=service._album_issue(album)
    manifest=service.completion_source_manifest(issue)
    if not manifest.get('provenance'):
        return None
    relative,=issue['tracks']
    source=Path(tag.staging_folder)/relative
    source_digest=sort.file_checksum(source).hex()
    hashes={str(p):sort.file_checksum(p).hex() for p in (target,*covers)}
    if not same_audio(source,target) or any(sort.file_checksum(Path(p)).hex()!=d for p,d in hashes.items()):
        return None
    mapping={relative:dict(source_sha256=source_digest,destination=str(target),destination_sha256=hashes[str(target)])}
    return service.CommitReceipt(hashes,input_map=mapping,source_manifest=manifest,
             asset_outputs={str(c):hashes[str(c)] for c in covers},
             evidence={'provenance':'confirmed_album_copy','partial':False,'owner':str(target)})


def _retirement(folder):
    relative=folder.relative_to(Path(sort.music_library_folder)).as_posix()
    key=hashlib.sha256(relative.encode()).hexdigest()
    script = Path(tag.script_folder)
    library = Path(sort.music_library_folder)
    if library.stat().st_dev != script.stat().st_dev:
        return library/'.mixie-pending-superseded-singles'/key
    return script/'.mixie_state'/'superseded-singles'/key


def _track_store(store,relative):
    key = hashlib.sha256(relative.as_posix().encode()).hexdigest()
    return store/'tracks'/key


def _target_proof(path,owner):
    return dict(audio=str(path), audio_sha256=sort.file_checksum(path).hex(),
                owner=str(owner), owner_sha256=sort.file_checksum(owner).hex())


def _check_owner(proof,album,held,root):
    audio,owner = Path(proof['audio']),Path(proof['owner'])
    if (not owner.is_relative_to(root) or '..' in owner.parts or owner.is_relative_to(album)
            or not audio.is_relative_to(album) or '..' in audio.parts):
        raise ValueError('Invalid superseded single paths.')
    previous = held/audio.relative_to(album)
    sort._safe_directory(previous.parent)
    sort._safe_directory(owner.parent)
    if (owner.is_symlink() or previous.is_symlink() or not owner.is_file() or not previous.is_file()
            or sort.file_checksum(previous).hex()!=proof['audio_sha256']
            or (sort.file_checksum(owner).hex()!=proof['owner_sha256'] and not same_audio(previous,owner))):
        raise ValueError('The retained album recording no longer verifies.')


def historical(path):
    """Resolve a superseded single only for read-only receipt and backup verification."""
    path = Path(path)
    root = Path(sort.music_library_folder)
    if path.exists() or not path.is_relative_to(root):
        return path
    relative = path.relative_to(root)
    if len(relative.parts)<2 or '..' in relative.parts:
        return path
    album = root.joinpath(*relative.parts[:2])
    leaf = path.relative_to(album)
    store = _retirement(album)
    # A B-side release can retain most of its working folder. Its removed
    # tracks get independent records and cannot stand in for any other leaf.
    individual = _track_store(store,leaf)
    is_track = os.path.lexists(individual/'owner.json')
    if is_track:
        store = individual
    record = store/'owner.json'
    if not os.path.lexists(record):
        return path
    sort._safe_directory(store)
    if record.is_symlink() or not record.is_file() or record.stat().st_nlink!=1:
        raise ValueError('Unsafe single retirement receipt.')
    data = json.loads(record.read_bytes())
    proofs = data.get('tracks') or [data]
    if (data.get('album')!=str(album) or (is_track and
            (len(proofs)!=1 or proofs[0].get('audio')!=str(path)))):
        raise ValueError('Invalid single retirement receipt.')
    held = sort._safe_directory(store/'files')
    for proof in proofs:
        _check_owner(proof,album,held,root)
    return held/leaf


def _retire_tracks(folder,tracks,matched):
    store = _retirement(folder)
    sort._safe_directory(store,create=True)
    # A single with unique B-sides or mixes stays browsable with its artwork.
    if len(matched)<len(tracks):
        for path,owner in matched.items():
            relative = path.relative_to(folder)
            one = _track_store(store,relative)
            held = one/'files'/relative
            sort._safe_directory(held.parent,create=True)
            if os.path.lexists(held):
                readback = json.loads((one/'owner.json').read_bytes())
                if (readback.get('album')==str(folder) and readback.get('tracks')
                        and readback['tracks'][0].get('audio')==str(path)):
                    _check_owner(readback['tracks'][0],folder,one/'files',Path(sort.music_library_folder))
                    if not held.is_symlink() and sort.file_checksum(held)==sort.file_checksum(path) and same_audio(path,owner):
                        path.unlink()
                        sort._sync_directory(path.parent)
                continue
            proof = _target_proof(path,owner)
            if not same_audio(path,owner):
                continue
            sort._atomic_json(one/'owner.json',dict(album=str(folder),tracks=[proof]))
            if (sort.file_checksum(path).hex()!=proof['audio_sha256'] or
                    sort.file_checksum(owner).hex()!=proof['owner_sha256']):
                continue
            path.rename(held)
            sort._sync_directory(path.parent)
            sort._sync_directory(held.parent)
            print(f'Kept {owner.relative_to(sort.music_library_folder)}. Removed the duplicate track from {folder.name}.')
        return
    held = store/'files'
    if os.path.lexists(held):
        record = json.loads((store/'owner.json').read_bytes())
        if record.get('album')!=str(folder):
            return
        for proof in record.get('tracks') or [record]:
            _check_owner(proof,folder,held,Path(sort.music_library_folder))
        if sort.file_manifest(folder)==sort.file_manifest(held):
            # Redelivery of the identical previously parked working folder.
            # Keep its original receipt and one recoverable copy of every file.
            temporary = Path(tempfile.mkdtemp(dir=store,prefix='reappeared-'))
            retired = temporary/'files'
            folder.rename(retired)
            try:
                if sort.file_manifest(retired)!=sort.file_manifest(held):
                    raise ValueError('Standalone single changed during retirement.')
            except BaseException:
                if not os.path.lexists(folder):
                    retired.rename(folder)
                raise
            sort._sync_directory(folder.parent)
            shutil.rmtree(temporary)
        return
    snapshot = sort.file_manifest(folder)
    expected = {folder/leaf for leaf in snapshot if Path(leaf).suffix.casefold() in constants.music_file_types}
    if expected!=set(matched):
        return
    proofs = [_target_proof(path,owner) for path,owner in matched.items()]
    if not all(same_audio(path,owner) for path,owner in matched.items()):
        return
    sort._atomic_json(store/'owner.json',dict(album=str(folder),tracks=proofs))
    if (sort.file_manifest(folder)!=snapshot or
            any(sort.file_checksum(Path(p['owner'])).hex()!=p['owner_sha256'] for p in proofs)):
        return
    folder.rename(held)
    sort._sync_directory(folder.parent)
    sort._sync_directory(store)
    print(f'All recordings from {folder.name} are present on albums. Removed the standalone single from the Music Library.')


def consolidate_library(active_folders=None):
    if active_folders is not None and not active_folders:
        return
    groups = library_albums()
    active_groups = groups if active_folders is None else {k:v for k,v in groups.items() if k in active_folders}
    for folder,tracks in groups.items():
        marked = bool(stage.pairing.SINGLE.search(folder.name))
        if not marked and len(tracks)!=1:
            continue
        try:
            matches = {}
            for path in tracks:
                row = tag.read_track_metadata(path)
                if not row or not row.get('title'):
                    continue
                if not marked and not single(dict(album=folder.name,tracks=[row])):
                    continue
                candidates = matching_tracks(dict(album=row['title'][0],tracks=[row]),
                                            groups if folder in active_groups else active_groups)
                if candidates:
                    matches[path]=min(candidates)[1]
            if matches:
                _retire_tracks(folder,tracks,matches)
        except (ValueError,OSError,RuntimeError,MutagenError) as error:
            print(f'Single consolidation deferred for {folder.name}: {error}')


def cohorts(rows):
    """Keep evidence from independently delivered editions together for identification."""
    blocks=defaultdict(list)
    for r in rows:
        blocks[r['source'],r['branch']].append(r)
    if len(blocks) == 1:
        yield rows
        return
    # A spelling difference in the album tag changes the whole file checksum.
    # The label-pairing pass already corroborated these variants with song tags.
    same_label = len({r.get('album') for r in rows}) == 1
    signatures = {}
    for (source,branch), tracks in blocks.items():
        release_ids = tuple(sorted({r['release'].casefold() for r in tracks if re.fullmatch(
            r'[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}', r.get('release',''))}))
        catalogs = tuple(sorted({r['catalog'] for r in tracks if r.get('catalog')}))
        edition = re.search(r'\b(deluxe|expanded|anniversary|remaster(?:ed)?|standard)\b',branch+' '+source,re.I)
        sequence = tuple(sorted((int(r['disc']),int(r['position']),r['song'][0]) for r in tracks
                                if r.get('position') and r['song'][0]))
        totals = {r.get('total') for r in tracks}
        positions = {(disc,number) for disc,number,title in sequence}
        complete = (len(tracks) >= 2 and len(positions) == len(tracks) and
                    (totals == {len(tracks)} or {n for d,n in positions} == set(range(1,len(tracks)+1))))
        files = tuple(sorted((int(r['disc']),int(r['position']),r['digest']) for r in tracks)) if complete and same_label else ()
        signatures[source,branch] = (release_ids,catalogs,edition[1].casefold() if edition else '',
                                     sequence if complete else (),files)
    distinct = any(len({v[i] for v in signatures.values() if v[i]}) > 1 for i in (0,1,3,4))
    distinct |= len({v[2] for v in signatures.values()}) > 1
    if not distinct:
        yield rows
        return
    # Unlabelled or partial deliveries stand on their own until identified.
    groups=defaultdict(list)
    for key,block in blocks.items():
        s=signatures[key]
        groups[s if any(s) else ('unidentified',key)].extend(block)
    yield from groups.values()


def separate_delivery_tracks(album, plan):
    """Recover complete, disjoint editions from older combined staging folders.

    Earlier staging linked repeated deliveries to the same working files. Each
    independent inventory must cover a numbered sequence or carry its own
    declared track total. A shared working track never belongs to two scans.
    """
    groups = defaultdict(set)
    leaves = {}
    for row in album['tracks']:
        leaf = Path(row['path']).relative_to(Path(sort.staging_folder) / plan['import_name']).as_posix()
        leaves[leaf] = row
        for origin in plan['tracks'][leaf]:
            parent = Path(origin).parent
            if stage.DISC.fullmatch(parent.name):
                parent = parent.parent
            groups[str(parent)].add(leaf)
    inventories = sorted({frozenset(g) for g in groups.values()}, key=lambda g: tuple(sorted(g)))
    if (len(inventories) < 2 or len({len(g) for g in inventories}) < 2
            or sum(map(len, inventories)) != len(leaves) or min(map(len, inventories)) < 2):
        return []
    for group in inventories:
        rows = [leaves[k] for k in group]
        positions = {(tag.parse_disc_number(r.get('disc_number'))[0] or 1,
                      int(tag.parse_track_number(r.get('track_number'))[0] or 0)) for r in rows}
        totals = set().union(*(tag.get_track_totals(r) for r in rows))
        declared = totals == {len(group)}
        numbered = positions == {(1, i) for i in range(1, len(group) + 1)}
        # Multiple historical purchases with exactly the same membership also
        # establish an independent inventory when a download has no numbering.
        repeats = sum(group == g for g in groups.values())
        if not (numbered or declared or repeats > 1):
            return []
    return [[leaves[k] for k in sorted(g)] for g in inventories]


def tagged_edition(album):
    """A consistent release tag nominates a candidate for ordinary audio verification."""
    tracks = album.get('tracks') or ()
    ids = {tuple(str(v).casefold() for v in row.get('local_release_id',())) for row in tracks}
    if len(ids)==1:
        values, = ids
        if len(values)==1 and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',values[0]):
            return values[0]
    return None


def edition_info(plan,album):
    ids=sorted(set(plan.get('compatible_ids') or ()))
    choice=(plan.get('interpretation') or {}).get('release_id')
    local={v for r in album.get('tracks',()) for v in r.get('local_release_id',()) if v in ids}
    explicit=choice or (next(iter(local)) if len(local)==1 else None)
    tracks=plan.get('release_tracks') or ()
    sequence=[(str(t.get('disc','1')),str(t.get('number','')),str(t.get('recording_id') or '')) for t in tracks]
    if (not ids and not explicit) or not sequence or any(not t[0].isdecimal() or not t[1].isdecimal() or not t[2] for t in sequence):
        return None
    return dict(ids=ids,selected=explicit,sequence=sorted(sequence,key=lambda t:(int(t[0]),int(t[1]))))


def edition_folder(service, parent, name, info):
    if not info:
        return name
    if not parent.is_dir() or not any(p.name==name or p.name.startswith(name+' [') for p in parent.iterdir()):
        return name
    root=Path(sort.music_library_folder)
    by_folder=defaultdict(list)
    for row in service._verified_imports().values():
        prior=(row.get('evidence') or {}).get('edition')
        if not prior:
            continue
        dest=next(iter(row.get('input_map',{}).values()),{}).get('destination')
        if not dest or not Path(dest).is_relative_to(root):
            continue
        parts=Path(dest).relative_to(root).parts
        if len(parts)<3:
            continue
        folder=root.joinpath(*parts[:2])
        if folder.parent==parent and (folder.name==name or folder.name.startswith(name+' [')) and folder.is_dir():
            by_folder[folder].append(prior)
    def compatible(old):
        if info['selected'] and old.get('selected') and info['selected']!=old['selected']:
            return False
        return (set(info['ids']) & set(old['ids']) and
                [list(t) for t in info['sequence']]==[list(t) for t in old['sequence']])
    for folder,previous in sorted(by_folder.items()):
        if all(compatible(o) for o in previous):
            return folder.name
    if parent/name not in by_folder:
        legacy=parent/name
        if not legacy.is_dir() or legacy.is_symlink():
            return name
        existing=[tag.read_track_metadata(p) for p in tag._scan_music_paths(legacy)]
        existing=[r for r in existing if r]
        tags={i for r in existing for i in r.get('local_release_id',())}
        coherent=(len(existing)>1 and len(existing) in {n for r in existing for n in tag.get_track_totals(r)})
        if not ((tags and not tags.intersection(info['ids'])) or
                (coherent and len(existing)!=len(info['sequence']))):
            return name
    key=info['selected'] or info['ids'][0]
    suffix=sort.safe_path_part(key)
    return f'{name} [{suffix}]'


def full_copy_receipt(service,album,folder,info,copies,plan):
    if not info or not folder.is_dir() or folder.is_symlink() or len(album['tracks'])<2:
        return None
    source_album=service._album_issue(album)
    manifest=service.completion_source_manifest(source_album)
    if not manifest.get('provenance'):
        return None
    candidates=defaultdict(list)
    for p in tag._scan_music_paths(folder):
        data=tag.read_track_metadata(p)
        if not data:
            return None
        candidates[song(data)].append(p)
    if sum(map(len,candidates.values())) != len(album['tracks']):
        return None
    mapping={}
    hashes={}
    for source in album['tracks']:
        matches=candidates.get(song(source),())
        if len(matches)!=1 or not same_audio(source['path'],matches[0]):
            return None
        wanted=tag.read_track_metadata(copies[Path(source['path']).resolve()])
        actual=tag.read_track_metadata(matches[0])
        fields=('artist','album_artist','album','title','track_number','disc_number','date','genre')
        if (not wanted or not actual or any(wanted.get(k)!=actual.get(k) for k in fields)
                or tag.get_track_totals(wanted)!=tag.get_track_totals(actual)
                or tag.get_disc_totals(wanted)!=tag.get_disc_totals(actual)):
            return None
        dest=str(matches[0])
        if dest in hashes:
            return None
        relative=Path(source['path']).relative_to(tag.staging_folder).as_posix()
        hashes[dest]=sort.file_checksum(Path(dest)).hex()
        mapping[relative]=dict(source_sha256=sort.file_checksum(Path(source['path'])).hex(),
                               destination=dest,destination_sha256=hashes[dest],identity=(plan.get('identities') or {}).get(str(source['path'])))
    assets={str(p):sort.file_checksum(p).hex() for p in folder.iterdir() if p.is_file() and
            not p.is_symlink() and p.stem.casefold() in ('cover','front','folder') and p.suffix.lower() in ('.jpg','.png','.jpeg')}
    if not assets or hashlib.sha256(plan['artwork']['data']).hexdigest() not in assets.values():
        return None
    return service.CommitReceipt({**hashes,**assets},input_map=mapping,source_manifest=manifest,
        asset_outputs=assets,evidence={'provenance':plan.get('provenance','independently_verified'),'duplicate_edition':True,
                  'edition':info,'partial':False,'interpretation':plan.get('interpretation'),
                  'decisions':plan.get('reviewed_decision'),'source_fingerprint':service.review_fingerprint(source_album)})


def reconcile_missing_copies(issues):
    """Adopt an already removed redundant working copy only if its original still proves equality."""
    plans=stage.records()
    root=Path(tag.staging_folder)
    candidates=[]
    for name,plan in plans.items():
        if not stage.pairing.SINGLE.search(plan['album']) or len(plan['tracks'])<2 or plan.get('direct'):
            continue
        folder=root/name
        if folder.is_dir() and not folder.is_symlink() and any(not (folder/p).exists() for p in plan['tracks']):
            candidates.append(name)
    if not candidates:
        return
    pinned=stage._pinned_albums(plans,issues)
    with sort._staging_lock():
        for name in candidates:
            if name in pinned:
                continue
            try:
                _reconcile_missing_album(name,root/name)
            except (OSError,ValueError,RuntimeError,KeyError,MutagenError,subprocess.SubprocessError) as error:
                print(f'Duplicate reconciliation deferred for {name}: {error}')


def _reconcile_missing_album(name,folder):
    plans=stage.records()
    if name not in plans:
        return
    old=plans[name]
    live=sort.file_manifest(folder)
    missing=set(old['payload_hashes'])-set(live)
    remaining=set(old['tracks'])-missing
    if (not remaining or not missing or not missing<=old['tracks'].keys() or
            any(old['payload_hashes'].get(p)!=h for p,h in live.items())):
        return
    stage.verify_transactions(old)
    new=deepcopy(old)
    def original(which):
        n,member=old['origins'][which].split('/',1)
        record=sort.staging_provenance(n,verify_payload=False)
        if not record or record['transaction_id']!=old['transactions'][n]:
            raise ValueError('Original download changed.')
        path=sort.delivery_folder(record)/member
        if sort.file_checksum(path).hex()!=old['payload_hashes'][which]:
            raise ValueError('Original audio changed.')
        return path
    for leaf in missing:
        source=original(leaf)
        source_meta=tag.read_track_metadata(source)
        if not source_meta:
            break
        hits=[r for r in remaining if song(tag.read_track_metadata(folder/r) or {})==song(source_meta)
              and same_audio(source,folder/r)]
        if len(hits)!=1:
            break
        winner,=hits
        new['tracks'][winner]=sorted(set(new['tracks'][winner]+new['tracks'][leaf]))
        import audio
        fp,error=audio.inspect_audio(folder/winner)
        if error or not fp:
            break
        proofs={}
        for origin in new['tracks'][winner]:
            n,member=origin.split('/',1)
            record=sort.staging_provenance(n,verify_payload=False)
            proofs[origin]=record['payload_hashes'][member]
        new.setdefault('fingerprint_copies',{})[winner]=dict(
            fingerprint_sha256=hashlib.sha256(fp['fingerprint'].encode()).hexdigest(),sources=proofs)
        for key in ('tracks','payload_hashes','origins','fingerprint_copies','unfiled'):
            new.get(key,{}).pop(leaf,None)
    else:
        stage.checked_plan(name,new)
        if stage.records()[name]==old and sort.file_manifest(folder)==new['payload_hashes']:
            stage._save({**plans,name:new})
            print(f'Reconciled {len(missing)} absent duplicate working track(s) in {name}.')
