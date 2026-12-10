"""Read a complete album's ripped-disc cues as local evidence without opening any FILE targets."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import unicodedata

import sort
import tag


def name_key(value):
    if not isinstance(value, str):
        return ()
    value = unicodedata.normalize('NFKD', value.casefold().replace('&', ' and '))
    value = ''.join(c for c in value if not unicodedata.combining(c))
    return tuple(re.findall(r'[^\W_]+', value))


def file_key(value):
    return name_key(re.sub(r'^\s*(?:\d{1,2}[-.])?\d{1,3}\s*[-._]\s*', '', value))


def _unquote(text):
    return text[1:-1] if len(text) >= 2 and text.startswith('"') and text.endswith('"') else text


def _sheet(data, path):
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = data.decode('cp1252', errors='replace')
    if '\x00' in text or '\ufffd' in text:
        return None
    album, performer, source = '', '', ''
    row, tracks = None, []
    disc_numbers = {int(m[1]) for part in path.parent.parts
                    if (m := re.fullmatch(r'(?:disc|disk|cd)[ ._-]*0*([1-9]\d?)', part, re.I))}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        key, value = parts[0].upper(), parts[1].strip()
        if key == 'REM':
            m = re.fullmatch(r'DISCNUMBER\s+"?(\d{1,2})"?', value, re.I)
            if m:
                disc_numbers.add(int(m[1]))
        elif key == 'FILE':
            m = re.fullmatch(r'(.+)\s+\S+', value)
            if not m:
                return None
            source = Path(_unquote(m[1]).replace('\\', '/')).stem
            row = None
        elif key == 'TRACK':
            m = re.fullmatch(r'(\d{1,3})\s+AUDIO', value, re.I)
            if not source or not m:
                return None
            row = {'file': source, 'number': int(m[1]), 'artist': performer, 'title': ''}
            tracks.append(row)
        elif key in ('TITLE', 'PERFORMER'):
            field = 'title' if key == 'TITLE' else 'artist'
            if row is not None:
                row[field] = _unquote(value)
            elif not tracks and not source:
                if field == 'title':
                    album = _unquote(value)
                else:
                    performer = _unquote(value)
    if (not tracks or len(disc_numbers) > 1 or 0 in disc_numbers
            or [r['number'] for r in tracks] != list(range(1, len(tracks)+1))
            or any(not r['title'] or not r['artist'] or len(r['title']) > 500 for r in tracks)):
        return None
    return album, next(iter(disc_numbers), None), tracks


def album_tracks(album, manifest, asset_root):
    """Require all discs, a unique physical file per row, exact album identity and known sidecar bytes."""
    if not asset_root or not isinstance(manifest, dict) or not manifest.get('provenance'):
        return {}
    root = Path(asset_root)
    owner = Path(tag.staging_folder) / str(manifest.get('import_name') or '')
    if root != owner and not root.is_relative_to(owner):
        return {}
    sheets = [(owner / name, digest) for name, digest in (manifest.get('payload_hashes') or {}).items()
              if Path(name).suffix.casefold() == '.cue' and (owner / name).is_relative_to(root)]
    if not sheets or len(sheets) > 40:
        return {}
    files = defaultdict(list)
    for row in album['tracks']:
        path = Path(row['path']).resolve()
        files[file_key(path.stem)].append(path)
    result, discs = {}, set()
    for sheet, digest in sheets:
        if '..' in sheet.parts or sheet.is_symlink() or not sheet.is_file() or sheet.stat().st_size > 512_000:
            return {}
        sort._safe_directory(sheet.parent)
        data = sheet.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError('The supplied cue sheet changed after staging.')
        parsed = _sheet(data, sheet.relative_to(root))
        if not parsed:
            return {}
        title, disc, tracks = parsed
        name_disc = re.fullmatch(r'(.+?)[ ._(/–—-]+(?:disc|cd|disk)\s*0*([1-9]\d?)[)\]]?', title, re.I)
        if name_disc and name_key(name_disc[1]) == name_key(album['album']):
            if disc and int(name_disc[2]) != disc:
                return {}
            title, disc = name_disc[1], int(name_disc[2])
        if name_key(title) != name_key(album['album']):
            return {}
        disc = disc or (1 if len(sheets) == 1 else None)
        if not disc or disc in discs:
            return {}
        discs.add(disc)
        if len({name_key(t['file']) for t in tracks}) != len(tracks):
            return {}
        for track in tracks:
            # An album-image CUE or a sheet for another edition cannot assign a slot.
            # FILE names are compared as text; they are never opened or resolved.
            matches = files.get(file_key(track['file']), ())
            if not matches:
                # Some rippers prefix the FILE name with performer/position and
                # the download organizer retains only the song title.
                tokens, title_key = file_key(track['file']), name_key(track['title'])
                if title_key and tokens[-len(title_key):] == title_key:
                    matches = files.get(title_key, ())
            if len(matches) != 1 or matches[0] in result:
                return {}
            result[matches[0]] = {**track, 'disc': disc, 'total': len(tracks), 'album': album['album']}
    if len(result) != len(album['tracks']) or discs != set(range(1,len(discs)+1)):
        return {}
    return result

def listening_record(path, cue, manifest, heard, rejected):
    """Scope one listening decision to the audio bytes, source delivery and complete sheet set."""
    if (heard != cue['title'] or not isinstance(rejected, str) or not rejected.strip()
            or len(rejected) > 500 or any(ord(c) < 32 for c in rejected)
            or name_key(heard) == name_key(rejected)):
        raise ValueError('The confirmed title must match the supplied cue and differ from the disputed fingerprint.')
    owner = Path(tag.staging_folder) / manifest['import_name']
    rel = Path(path).relative_to(owner).as_posix()
    files = manifest['payload_hashes']
    sheets = {key: value for key, value in files.items() if Path(key).suffix.casefold() == '.cue'}
    if rel not in files or not sheets or not manifest.get('provenance'):
        raise ValueError('Listening confirmation needs a staged file and authenticated cue sheets.')
    return {'version':1, 'import_name':manifest['import_name'], 'path':rel, 'sha256':files[rel],
            'album':cue['album'], 'disc':cue['disc'], 'position':cue['number'], 'artist':cue['artist'],
            'heard':heard, 'rejected':rejected, 'cues':sheets}


def listening_confirmation(record, *, save=False):
    encoded = json.dumps(record, ensure_ascii=False, sort_keys=True).encode('utf-8')
    directory = sort._safe_directory(Path(tag.script_folder) / '.mixie_state' / 'cue-confirmations',
                                     create=save, missing_ok=not save)
    path = directory / (hashlib.sha256(encoded).hexdigest()+'.json')
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('Unsafe listening confirmation path.')
    if path.exists():
        if json.loads(path.read_bytes()) != record:
            raise ValueError('Saved listening confirmation differs from its pinned contents.')
        return True
    if save:
        sort._atomic_json(path, record)
    return save
