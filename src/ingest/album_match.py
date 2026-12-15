"""Resolve ambiguous fingerprint results against a complete, named album.

The result supplies labels and positions. Several retail releases may fit, so
the caller never writes a guessed pressing ID or marks a manual decision.
"""
from pathlib import Path
import re

import lookup
import mixie_album_defaults as defaults
import mixie_config
import mixie_delivery_context as delivery
import mixie_edition_labels as versions
import mixie_recording_tags as labels
import review

# The catalog sometimes rounds track lengths to whole seconds. Only the
# specific release gets this tolerance. Duplicate detection stays separate.
ROUNDING_MS = 1000
MAX_NAMED = 24
VOLUMES = dict(one='1', two='2', three='3', four='4', five='5', six='6',
               seven='7', eight='8', nine='9', ten='10')


def album_key(title):
    """Allow a volume label and 'Greatest Hits' to move, retaining their meaning."""
    words = list(labels.name_key(title))
    volume = None
    for i, word in enumerate(words[:-1]):
        if word in ('vol', 'volume'):
            number = VOLUMES.get(words[i + 1], words[i + 1])
            if number.isdigit():
                volume = number
                del words[i:i+2]
                break
    if words[-2:] == ['greatest', 'hits']:
        words = words[-2:] + words[:-2]
    return tuple(words), volume


def _inputs(album, audits):
    """Intersect membership by file before downloading any individual edition."""
    inputs = {}
    shared = None
    name = album_key(album['album'])
    if name[0] in ((), ('unknown',), ('unknown', 'album'), ('untitled',)):
        return {}, set()
    for row in album['tracks']:
        path = Path(row['path']).resolve()
        audit = audits.get(path, {})
        assessment = audit.get('assessment') or {}
        if (path in inputs or audit.get('status') not in ('preliminary_match', 'needs_review')
                or assessment.get('complete') is not True or assessment.get('errors')
                or assessment.get('release_id') or row.get('local_release_id')
                or (audit.get('evidence') or {}).get('lookup_state') != 'complete'
                or any(len(row.get(k) or ()) != 1 or not versions._label(row[k][0])
                       for k in ('album', 'artist', 'title'))
                or album_key(row['album'][0]) != name):
            return {}, set()
        evidence = delivery._audio(audit)
        if not evidence:
            return {}, set()
        duration, candidates, anchor = evidence
        available = {}
        nominated = set()
        for candidate in candidates:
            rid = candidate['recording_id']
            if anchor and anchor != rid:
                continue
            if candidate['status'] != 'verified' and candidate['reasons'] != ['duration_conflict']:
                continue
            record = candidate['details']
            if record.get('id') != rid or not versions._label(record.get('title')):
                continue
            available[rid] = candidate
            for edition in record.get('release-list') or ():
                if (isinstance(edition, dict) and versions._label(edition.get('id'))
                        and versions._label(edition.get('title'))
                        and edition.get('status') in (None, 'Official')
                        and album_key(edition.get('title')) == name):
                    nominated.add(edition['id'])
        shared = nominated if shared is None else shared & nominated
        if not shared:
            return {}, set()
        inputs[path] = row, duration, available, anchor
    return inputs, shared


def _edge(candidate, track, duration):
    """A printed length can explain a bad generic duration, never a missing hit."""
    length = lookup._positive_integer(track.get('length'))
    if not length:
        return False
    delta = abs(round(duration * 1000) - length)
    if delta > ROUNDING_MS:
        return False
    return candidate['status'] == 'verified' or (
        candidate['reasons'] == ['duration_conflict'] and candidate['duration_difference'] <= 10)


def _competing_version(candidate, choices):
    """A tied live take or different edit of this song still needs a decision."""
    record = candidate['details']

    def song(title):
        return labels.name_key(re.split(r'\s*[(\[]|\s+[-–—]\s+', title, maxsplit=1)[0])

    for other in choices.values():
        if (other is candidate or other['status'] != 'verified'
                or other['duration_difference'] > delivery.TIGHT_SECONDS):
            continue
        alternate = other['details']
        if (song(record['title']) != song(alternate['title'])
                or not labels._credit_agrees(review._credit(record), review._credit(alternate), alternate)):
            continue
        # A separate spatial presentation off this edition is common in the
        # catalog. It supplies no evidence for replacing a studio title.
        if (alternate.get('disambiguation') or '').casefold() == 'dolby atmos mix':
            alternate = dict(alternate, disambiguation='')
        if (versions._rendition(record) != versions._rendition(alternate)
                or versions._conflicting_version(record, alternate)):
            return True
    return False


def _labels(row, candidate, track, slot, anchor):
    record = candidate['details']
    title, artist = row['title'][0], row['artist'][0]
    printed, credit = track['title'], review._credit(track)
    if not versions._label(credit) or not versions._label(review._credit(record)):
        return None
    # A featured artist can already be the supplied credit on a compilation.
    # Never replace that credit with an unrelated artist from a tied fingerprint.
    performers = {labels.name_key((entry.get('artist') or {}).get('name') or entry.get('name'))
                  for entry in track.get('artist-credit') or () if isinstance(entry, dict)}
    if (not labels._credit_agrees(artist, credit, track) and labels.name_key(artist) not in performers
            or not labels._credit_agrees(credit, review._credit(record), record)):
        return None
    source = {'title': title}
    release = {'title': printed, 'disambiguation': track.get('recording_disambiguation') or ''}
    if (versions._rendition(source) != versions._rendition({'title': printed})
            or any((versions._rendition(item) - {'explicit', 'clean'}) - versions._rendition(source)
                   or versions._conflicting_version(source, item) for item in (release, record))):
        return None
    # Keep sensible local punctuation, casing and guest credits. A uniquely
    # assigned recording and its printed title must agree to repair a title.
    output = title
    if not delivery._source_title(title.replace(' + ', ' & '), printed.replace(' + ', ' & '), slot):
        truncated = len(title) >= 32 and printed.casefold().replace('’', "'").startswith(
            title.casefold().replace('’', "'"))
        if (not labels.same_song_label(record['title'], printed) or not (anchor or truncated)
                or candidate['status'] != 'verified'):
            return None
        output = printed
    return dict(slot=slot, title=output, artist=artist, ids=[record['id']],
                printed_title=printed, printed_credit_verified=True, basis='whole_delivery_tracklist')


def _map(inputs, slots):
    if len(inputs) != len(slots) or len({v['recording_id'] for v in slots.values()}) != len(slots):
        return None
    edges = {}
    for path, (_, duration, choices, _) in inputs.items():
        edges[path] = {pos for pos, track in slots.items()
                       if (hit := choices.get(track['recording_id'])) and _edge(hit, track, duration)}
    assignment = lookup.unique_track_assignment(edges)
    if set(assignment.values()) != set(slots):
        return None
    mapped = {}
    verified = 0
    for path, pos in assignment.items():
        row, duration, choices, anchor = inputs[path]
        track = slots[pos]
        candidate = choices[track['recording_id']]
        proof = _labels(row, candidate, track, pos, anchor)
        if not proof or _competing_version(candidate, choices):
            return None
        verified += candidate['status'] == 'verified'
        mapped[path] = proof
    # A handful of rounded compilation tracks must not identify an entire album.
    if verified * 3 < 2 * len(mapped):
        return None
    return mapped


def resolve(album, audits):
    """Accept one unambiguous musical sequence across the named, official releases."""
    if len(audits) < 3 or not any(a.get('status') == 'needs_review' for a in audits.values()):
        return {}, []
    artist = defaults.album_artist(album['tracks'])
    if labels.name_key(artist) in ((), ('various', 'artists'), ('unknown',), ('unknown', 'artist')):
        return {}, []
    inputs, ids = _inputs(album, audits)
    if not ids or len(ids) > MAX_NAMED:
        return {}, []
    answers = []
    agreed = None
    region = mixie_config.load()['release_region']
    for rid, meta, slots in delivery._references(ids, limit=MAX_NAMED, expected_size=len(inputs)):
        if (meta.get('release_type') not in ('Album', 'EP')
                or album_key(album['album']) != album_key(meta['album'])
                or not labels._credit_agrees(artist, meta['album_artist'], {})):
            continue
        mapped = _map(inputs, slots)
        if not mapped:
            continue
        # A second catalog ID alone need not change the displayed label.
        # Keep different performers, edits and disc layouts distinct.
        signature = {}
        for path, proof in mapped.items():
            slot = proof['slot']
            track = slots[slot]
            record = inputs[path][2][track['recording_id']]['details']
            printed = {'title': track['title'], 'disambiguation': track.get('recording_disambiguation') or ''}
            signature[path] = (slot, proof['title'], labels.name_key(track['title']),
                               labels.name_key(review._credit(track)), labels.name_key(record['title']),
                               labels.name_key(review._credit(record)), lookup._positive_integer(record.get('length')),
                               versions._rendition(record),
                               versions._rendition(printed), versions._version_descriptions(record),
                               versions._version_descriptions(printed))
        signature['edition'] = (versions._rendition(meta), versions._version_descriptions(meta))
        if agreed is not None and signature != agreed:
            return {}, []
        agreed = signature
        answers.append((mixie_config.region_rank(meta, region), rid, mapped))
    if not answers:
        return {}, []
    answers.sort()
    return answers[0][2], [rid for _, rid, _ in answers]
