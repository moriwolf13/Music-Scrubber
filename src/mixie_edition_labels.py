"""Verify a recording title also printed under another name on the supplied edition."""
from pathlib import Path
import re

import audio
import lookup
import mixie_recording_tags as labels
import review

MAX_EDITIONS = 12


def _version_parts(record):
    title = record.get('title') or ''
    parts = re.findall(r'\(([^()]*)\)|\[([^\[\]]*)\]|\s[-–—]\s(.+)$', title)
    return [part for group in parts for part in group if part] + [record.get('disambiguation') or '']


def _part_flags(text):
    flags = set(lookup._material_recording_version({'disambiguation': text})) - {'edit'}
    flags.update(re.findall(r'\b(?:clean|explicit|rehearsal|dub|sped|slowed|unplugged|reprise)\b', text.casefold()))
    return flags


def _rendition(record):
    return {flag for text in _version_parts(record) for flag in _part_flags(text)}


def _version_descriptions(record):
    # "2018 Mix" and "2024 Mix" are different even when both providers say "mix".
    descriptions = {}
    for text in _version_parts(record):
        flags = _part_flags(text)
        key = labels.name_key(text)
        for flag in flags:
            if key != labels.name_key(flag):
                descriptions.setdefault(flag, set()).add(key)
    return descriptions


def _conflicting_version(first, second):
    a, b = _version_descriptions(first), _version_descriptions(second)
    return any(a[flag] != b[flag] for flag in a.keys() & b.keys())


def _work_ids(record):
    relations = record.get('work-relation-list')
    if relations is None:
        try:
            relations = lookup.get_recording_work_relations(record['id'])
        except (ValueError, OSError, lookup.musicbrainzngs.MusicBrainzError):
            return set()
    return {r['work']['id'] for r in relations if isinstance(r, dict) and r.get('type') == 'performance'
            and not r.get('attribute-list') and isinstance(r.get('work'), dict)
            and isinstance(r['work'].get('id'), str) and r['work']['id']}


def _label(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 500 and all(
        ord(c) >= 32 and not 127 <= ord(c) <= 159 for c in value)


def _file_evidence(album, by_path):
    files = {}
    for row in album['tracks']:
        path = Path(row['path']).resolve()
        title, artist = row.get('title') or (), row.get('artist') or ()
        if len(title) != 1 or len(artist) != 1 or not all(map(_label, (title[0], artist[0]))):
            return {}
        if by_path[path].get('status') not in ('preliminary_match','needs_review'):
            return {}
        checked = labels._audio_candidates(by_path[path])
        if not checked or not checked[0]:
            return {}
        records, duration = checked
        variants = {}
        for item in records:
            record = item['details']
            if (not _label(record.get('title')) or not _label(review._credit(record))
                    or not labels._credit_agrees(artist[0], review._credit(record), record)):
                return {}
            variants[item['recording_id']] = record
        anchor = lookup._accepted_recording(by_path[path], independent=True) or {}
        files[path] = (title[0], artist[0], variants, duration, anchor.get('id'))
    return files


def _candidate_labels(title, records, chosen, printed, album):
    target = records[chosen]
    raw = target['title']
    printed_flags, source_flags = _rendition({'title':printed}), _rendition({'title':title})
    target_flags = _rendition(target)
    local, credit = {'title':title}, {'title':printed}
    if (printed_flags != source_flags or not target_flags <= source_flags
            or _conflicting_version(local, credit) or _conflicting_version(credit, target)
            or _conflicting_version(local, target)):
        return None
    for other in records.values():
        # A common work cannot settle a competing performance, live take, or explicit/clean variant.
        if (not _rendition(other) <= (source_flags | target_flags)
                or any(_conflicting_version(other, record) for record in (local, credit, target))):
            return None
        if (other['id'] == chosen or labels.same_song_label(other['title'], title)
                or labels.same_song_label(other['title'], raw)):
            continue
        edit_name, linked = labels._edit_labels(title, other, album)
        if linked and edit_name:
            continue
        works = _work_ids(target)
        if len(works) != 1 or works != _work_ids(other):
            return None
    # An edition can print a specific mix on a recording with a generic catalog title.
    return title if source_flags - target_flags or (
        _version_descriptions(local) and not _version_descriptions(target)) else raw


def _map_edition(album, meta, tracks, files):
    if (meta.get('status') != 'Official' or meta.get('release_type') not in ('Album', 'EP')
            or not _label(meta.get('album_artist')) or not _label(meta.get('album'))):
        return None
    source = labels.name_key(album['album'])
    qualified = meta['album'] + ' ' + (meta.get('disambiguation') or '')
    if source not in (labels.name_key(meta['album']), labels.name_key(qualified)):
        return None
    if not getattr(tracks,'complete',False) or len(tracks) != len(files):
        return None
    remote = {}
    slots = set()
    for track in tracks:
        recording = track.get('recording_id')
        slot = tuple(lookup._positive_integer(track.get(k)) for k in ('disc','number'))
        if (not recording or recording in remote or not _label(track.get('title'))
                or None in slot or slot in slots):
            return None
        remote[recording] = (track, slot)
        slots.add(slot)
    discs = {d for d,n in slots}
    if (discs != set(range(1,len(discs)+1)) or any(
            sorted(n for d,n in slots if d==disc) != list(range(1,1+sum(d==disc for d,n in slots))) for disc in discs)):
        return None
    mapped, used, anchors = {}, set(), 0
    for path, (title, artist, records, duration, anchor) in files.items():
        if not labels._credit_agrees(artist, meta['album_artist'], {}):
            return None
        options = []
        for rid in records.keys() & remote.keys():
            track, slot = remote[rid]
            length = lookup._positive_integer(track.get('length') or track.get('recording_length'))
            if (length and abs(length/1000 - duration) <= audio.MAX_DURATION_DIFFERENCE
                    and labels.same_song_label(title, track['title'])):
                options.append((rid,track,slot))
        if len(options) != 1:
            return None
        rid, track, slot = options[0]
        if slot in used or (anchor and anchor != rid):
            return None
        selected = _candidate_labels(title, records, rid, track['title'], album['album'])
        if not selected:
            return None
        used.add(slot)
        anchors += int(anchor == rid)
        mapped[path] = {'title':selected,'artist':review._credit(records[rid]),'ids':[rid],
                        'basis':'recording_on_named_edition','named_releases':[],
                        'slot':slot,'printed_title':track['title']}
    return mapped if anchors >= 2 and used == slots else None


def edition_labels(album, by_path, release_ids):
    """A whole one-to-one match on a named edit; two independent recording IDs anchor its sequence."""
    if release_ids is None or len(album['tracks']) < 3 or not re.search(
            r'\b(?:edit|mix|version|edition|remaster(?:ed)?)\b', album.get('album') or '', re.I):
        return {}, []
    files = _file_evidence(album, by_path)
    if not files or sum(bool(state[4]) for state in files.values()) < 2:
        return {}, []
    # Only releases nominated by the supplied tracks' acoustic candidates can supply evidence.
    source_key = labels.name_key(album['album'])
    memberships = [r for state in files.values() for record in state[2].values()
                   for r in record.get('release-list') or () if isinstance(r, dict) and isinstance(r.get('id'),str)]
    exact = {r['id'] for r in memberships if isinstance(r.get('title'),str)
             and source_key in (labels.name_key(r['title']),
                                labels.name_key(r['title']+' '+str(r.get('disambiguation') or '')))}
    identifiers = exact | (set(release_ids) & {r['id'] for r in memberships})
    if len(identifiers) > MAX_EDITIONS:
        return {}, []
    selected, agreeing = {}, []
    for identifier in sorted(identifiers):
        try:
            meta = lookup.get_release_metadata(identifier)
            if meta.get('release_id') != identifier:
                continue
            tracks = lookup.get_release_tracklist(identifier)
        except (ValueError, OSError, lookup.musicbrainzngs.MusicBrainzError):
            continue
        mapping = _map_edition(album, meta, tracks, files)
        if mapping is None:
            continue
        # Capitalization of a printed alias can vary between physical editions.
        signature = {p:(v['title'],v['artist'],v['ids'][0],v['slot']) for p,v in mapping.items()}
        if selected and signature != selected:
            return {}, []
        selected = signature
        if not agreeing:
            accepted = mapping
        agreeing.append(identifier)
    if not agreeing or not any(labels.name_key(alias['printed_title']) != labels.name_key(alias['title'])
                               or _rendition({'title':alias['printed_title']}) for alias in accepted.values()):
        return {}, []
    for row in accepted.values():
        row['named_releases'] = agreeing
    return accepted, agreeing
