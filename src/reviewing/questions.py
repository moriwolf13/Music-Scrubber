"""Present source-bound questions using the same actions from both review interfaces."""
import hashlib
import json
from pathlib import Path
import subprocess

from media.streams import open_audio as File
import constants
import lookup
import mixie_artwork as art
import mixie_album_purchase as purchase
import mixie_cue as cue
import mixie_recording_tags as labels
import review
import sort
import tag


def _record(fingerprint, name, *, write=None):
    if not sort._is_sha256(fingerprint) or name not in ('cover','hold'):
        raise ValueError('Invalid saved review answer.')
    root = sort._safe_directory(Path(tag.script_folder)/'.mixie_state'/'review-answers',
                                create=write is not None, missing_ok=write is None)
    path = root/(fingerprint+'-'+name+'.json')
    if path.is_symlink() or path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError('Unsafe saved review answer.')
    if write is not None:
        sort._atomic_json(path, write)
    if path.exists():
        return json.loads(path.read_bytes())


def selected_cover(fingerprint):
    return _record(fingerprint, 'cover')


def held_track(fingerprint):
    return _record(fingerprint, 'hold')


def _option(label, path, digest, *, frame=None):
    return {'label':label, 'path':str(path), 'sha256':digest, 'frame':frame}


def _cover_options(service, issue, group, root):
    tracks = [Path(t['path']) for t in group['tracks']]
    missing = [p.name for p in tracks if not art.cover_frames(art.pictures(File(p)))]
    if not missing:
        return None
    candidates = {}
    def offer(path, label, data, frame=None):
        result = art._usable(data, label)
        if result:
            digest = hashlib.sha256(data).hexdigest()
            candidates.setdefault(digest, _option(label, path, digest, frame=frame))
    if root:
        for p in sorted(root.iterdir()):
            if (p.stem.casefold() in ('cover','front','folder') and p.suffix.lower() in ('.jpg','.jpeg','.png','.webp')
                    and not p.is_symlink() and p.is_file() and p.stat().st_size <= art.MAX_BYTES):
                offer(p, p.name, p.read_bytes())
    conflict = issue.get('artwork_details') or issue.get('details') or {}
    for c in conflict.get('candidates', ()) if conflict.get('kind') == 'artwork_conflict' else ():
        p = Path(c.get('path',''))
        if (p.parent == Path(tag.script_folder)/'.review_artwork' and not p.is_symlink() and p.is_file()
                and p.stat().st_size <= art.MAX_BYTES and sort.file_checksum(p).hex() == c.get('sha256')):
            offer(p, c.get('label') or p.name, p.read_bytes())
    for p in tracks:
        for index, pic in enumerate(art.cover_frames(art.pictures(File(p)))):
            offer(p, 'Cover in '+p.name, pic.data, index)
    return {'kind':'cover','prompt':f"Which front cover should fill {len(missing)} missing track cover(s)?",
            'evidence':'Missing: '+', '.join(missing), 'options':list(candidates.values()), 'media':[]}


def relevant(issue):
    details = issue.get('details') or {}
    return (details.get('kind') in ('metadata_conflict','artwork_conflict') or issue.get('artwork_details')
            or any(term in str(issue.get('reason') or details.get('reason') or '').casefold()
                   for term in ('cue','fingerprint identifies','decoded audio differs','cover','artwork')))


def question(service, issue):
    """Use only the chosen album and its current evidence. Reading never saves a choice."""
    details = issue.get('details') or {}
    reason = str(issue.get('reason') or details.get('reason') or '')
    reason_key = reason.casefold()
    if service._archive_pending(issue) or service._pending_retry_has_user_choices(issue):
        return None
    if not relevant(issue):
        return None
    manifest = service.completion_source_manifest(issue)
    if not manifest.get('provenance'):
        return None
    fp = service.completion_fingerprint(issue['import_name'], service._source_rows(issue, manifest), manifest)
    if any(pin not in (None,fp) for pin in (issue.get('source_fingerprint'), details.get('source_fingerprint'))):
        return None
    group = {'album':issue['album'], 'tracks':[tag.read_track_metadata(Path(tag.staging_folder)/p) for p in issue['tracks']]}
    if not all(group['tracks']):
        return None
    root = service.album_asset_root(group)
    q = None
    if 'cue' in reason_key or 'fingerprint identifies' in reason_key:
        audits = {str(a.get('path')):a for a in details.get('tracks', ())}
        for path, row in cue.album_tracks(group,manifest,root).items():
            rel = path.relative_to(Path(tag.staging_folder)).as_posix()
            audit = audits.get(rel) or audits.get(str(path)) or {}
            accepted = lookup._accepted_recording(audit, independent=True) or {}
            other = accepted.get('title')
            if (not other or labels.same_song_label(other, row['title'])
                    or not labels._credit_agrees(row['artist'],review._credit(accepted),accepted)):
                continue
            record = cue.listening_record(path, row, manifest, row['title'], other)
            if cue.listening_confirmation(record):
                continue
            q = {'kind':'listen','prompt':f'Which song do you hear in {path.name}?',
                 'evidence':f"The supplied cue lists {row['title']} at {row['disc']}/{row['number']}. The fingerprint identifies {other}.",
                 'media':[_option('Play staged track',path,record['sha256'])],
                 'options':[{'label':row['title']},{'label':other+' (hold for correction)'}], 'record':record}
            break
    elif 'decoded audio differs' in reason_key and len(group['tracks']) == 1:
        row = group['tracks'][0]
        source = Path(row['path'])
        artist = service._suggest_album_artist([row]) or next(iter(row.get('artist') or ()), '')
        if artist:
            library = Path(sort.music_library_folder)
            parent = sort._safe_directory(library/sort.safe_path_part(artist), missing_ok=True)
            name = sort.safe_path_part(issue['album'])
            folders = [d for d in parent.iterdir() if d.name == name or d.name.startswith(name+' (Incomplete, ')] if parent.is_dir() else []
            targets = []
            for d in folders:
                sort._safe_directory(d)
                for n in sort.file_manifest(d):
                    p = d/n
                    if p.suffix.casefold() in constants.music_file_types and purchase.same_purchase_slot(tag.read_track_metadata(p), row):
                        targets.append(p)
            if len(targets) == 1:
                target, = targets
                record = purchase.keep_library_record(source,sort.file_checksum(source).hex(),target,sort.file_checksum(target).hex())
                if not purchase.keep_library_choice(record):
                    q = {'kind':'purchase','prompt':f'Keep the library recording of {source.stem}? After verification the different download will be removed without a backup.',
                         'evidence':reason, 'record':record, 'options':[{'label':'Keep library and discard download'}],
                         'media':[_option('Play purchase',source,record['purchase_sha256']),
                                  _option('Play library copy',target,record['library_sha256'])]}
    elif ('cover' in reason_key or 'artwork' in reason_key or issue.get('artwork_details')) and not selected_cover(fp):
        q = _cover_options(service, issue, group, root)
    if not q and details.get('kind') == 'metadata_conflict' and details.get('field') in ('title','artist'):
        field = details['field']
        path = Path(str(details.get('path') or ''))
        stage = Path(tag.staging_folder)
        if not path.is_absolute():
            path = stage/path
        eligible = [p for p in issue['tracks'] if stage/p == path]
        if len(eligible) == 1:
            row = next(r for r in group['tracks'] if Path(r['path']) == path)
            values = list(dict.fromkeys([*(row.get(field) or ()),details.get('reference_value')]))
            values = [v for v in values if isinstance(v,str) and v.strip()]
            if len(values) > 1:
                q = {'kind':'field','prompt':f"Which {field} should {path.name} use?",'evidence':reason,
                     'field':field,'relative':eligible[0],'media':[_option('Play track',path,sort.file_checksum(path).hex())],
                     'options':[{'label':v} for v in values]}
    if q:
        q['fingerprint'] = fp
        q['token'] = hashlib.sha256(json.dumps(q, sort_keys=True).encode()).hexdigest()
    return q


def _image(option):
    p = Path(option['path'])
    if p.is_symlink() or not p.is_file():
        raise ValueError('The selected cover changed.')
    frame = option['frame']
    if frame is None:
        if p.stat().st_size > art.MAX_BYTES:
            raise ValueError('The selected cover is oversized.')
        data = p.read_bytes()
    else:
        data = art.cover_frames(art.pictures(File(p)))[frame].data
    if hashlib.sha256(data).hexdigest() != option['sha256']:
        raise ValueError('The selected cover changed.')
    return data


def respond(service, issue, token, action, index=0):
    q = question(service, issue)
    if not q or token != q['token']:
        raise ValueError('The question or its files changed. Open the question again.')
    if action == 'evidence':
        return q['evidence']
    if action == 'file' and q['kind'] == 'cover':
        path = Path(index).expanduser().absolute()
        sort._safe_directory(path.parent)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > art.MAX_BYTES:
            raise ValueError('Select an ordinary JPEG, PNG or WebP up to 20 MB.')
        cover = art.snapshot_artwork(path.read_bytes(), root=Path(tag.script_folder)/'.review_artwork')
        if service.review_fingerprint(issue) != q['fingerprint']:
            raise ValueError('Delivery changed while choosing the cover.')
        _record(q['fingerprint'], 'cover', write=cover)
        return 'Cover saved for the album folder and tracks missing one.'
    options = q['media'] if action == 'play' else q['options']
    if type(index) is not int or not 0 <= index < len(options):
        raise ValueError('Select one of the displayed choices.')
    option = options[index]
    if action == 'play':
        path = Path(option['path'])
        if path.is_symlink() or not path.is_file() or sort.file_checksum(path).hex() != option['sha256']:
            raise ValueError('The audition file changed.')
    elif action == 'view' and q['kind'] == 'cover':
        path = Path(art.snapshot_artwork(_image(option), root=Path(tag.script_folder)/'.review_artwork')['path'])
    elif action == 'choose':
        if q['kind'] == 'listen':
            record = q['record']
            if index == 0:
                cue.listening_confirmation(record, save=True)
            else:
                _record(q['fingerprint'],'hold',write={'file':record['path'], 'heard':record['rejected']})
                return 'Listening result saved. This delivery is held for a corrected file or a reviewed interpretation.'
        elif q['kind'] == 'field':
            import reviewing.decisions as mixie_review_ui
            issues = service.load_review_queue()
            rows = [r for r in issues if r.get('import_name') == issue['import_name'] and r.get('tracks') == issue['tracks']]
            if len(rows) != 1 or rows[0] != issue:
                raise ValueError('The saved review changed. Reopen it before choosing a tag.')
            mixie_review_ui.save_choice(service,rows[0],issues,field=q['field'],value=option['label'],relative=q['relative'])
            issue.update(rows[0])
            return 'Tag choice saved. Preview the album and approve the remaining interpretation when ready.'
        elif q['kind'] == 'purchase':
            purchase.keep_library_choice(q['record'],save=True)
        else:
            selected = art.snapshot_artwork(_image(option), root=Path(tag.script_folder)/'.review_artwork')
            _record(q['fingerprint'],'cover',write=selected)
        return 'Answer saved. Recheck this album in Review to use your choice.'
    else:
        raise ValueError('Unknown review action.')
    subprocess.Popen(['xdg-open',str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return f'Opened {path.name}.'
