"""Resolve ambiguous fingerprint results against a complete, named album.

The result supplies labels and positions. Several retail releases may fit, so
the caller never writes a guessed pressing ID or marks a manual decision.
"""
from collections import defaultdict
from pathlib import Path
import re

import lookup
import mixie_album_defaults as defaults
import mixie_config
import mixie_delivery_context as delivery
import mixie_edition_labels as versions
import mixie_recording_tags as labels
import review
from ingest import edition_match as match

LARGE_CATALOG = 24


def _inputs(album, audits):
    """Intersect membership by file before downloading any individual edition."""
    inputs = {}
    shared = None
    name = match.album_key(album['album'])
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
                or not match.same_album(match.album_key(row['album'][0]), name)):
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
                        and match.same_album(match.album_key(edition['title']), name)):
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
    if delta > match.ROUNDING_MS:
        return False
    return candidate['status'] == 'verified' or (
        candidate['reasons'] == ['duration_conflict'] and candidate['duration_difference'] <= 10)


def _competing_version(candidate, choices):
    """A tied live take or different edit of this song still needs a decision."""
    record = candidate['details']

    def song(title):
        return match.words(re.split(r'\s*[(\[]|\s+[-–—]\s+', title, maxsplit=1)[0])

    for other in choices.values():
        if (other is candidate or other['status'] != 'verified'
                or other['duration_difference'] > delivery.TIGHT_SECONDS):
            continue
        alternate = other['details']
        if (not match.close_words(song(record['title']), song(alternate['title']))
                or not labels._credit_agrees(review._credit(record), review._credit(alternate), alternate)):
            continue
        # A separate spatial presentation off this edition is common in the
        # catalog. It supplies no evidence for replacing a studio title.
        if (alternate.get('disambiguation') or '').casefold() == 'dolby atmos mix':
            alternate = dict(alternate, disambiguation='')
        if (match.version_key(record)[0] != match.version_key(alternate)[0]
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
    source_guest, recording_guest = (labels._FEATURE.search(c) for c in (artist, review._credit(record)))
    if source_guest and recording_guest and labels.name_key(source_guest[1]) != labels.name_key(recording_guest[1]):
        return None
    performers = {labels.name_key((entry.get('artist') or {}).get('name') or entry.get('name'))
                  for entry in track.get('artist-credit') or () if isinstance(entry, dict)}
    if (not labels._credit_agrees(artist, credit, track) and labels.name_key(artist) not in performers
            or not labels._credit_agrees(credit, review._credit(record), record)):
        return None
    source = {'title': title}
    release = {'title': printed, 'disambiguation': track.get('recording_disambiguation') or ''}
    source_flags = match.version_key(source)[0]
    if source_flags != match.version_key({'title': printed})[0]:
        return None
    for item in (release, record):
        extra = match.version_key(item)[0] - source_flags
        if not source_flags & match.RATINGS:
            extra -= match.RATINGS
        if extra or versions._conflicting_version(source, item):
            return None
    # Keep sensible local punctuation, casing and guest credits. A uniquely
    # assigned recording and its printed title must agree to repair a title.
    output = title
    local, catalog, heard = map(match.words, (title, printed, record['title']))
    if not delivery._source_title(title, printed, slot) and not (local and local == catalog):
        truncated = len(title) >= 32 and printed.casefold().replace('’', "'").startswith(
            title.casefold().replace('’', "'"))
        if candidate['status'] != 'verified':
            return None
        if catalog == heard and match.close_words(local, catalog):
            output = printed
        elif labels.same_song_label(record['title'], printed) and (anchor or truncated):
            output = printed
        elif local != heard or not match.close_words(local, catalog):
            return None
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


def worth_checking(audits):
    """Leave an independently verified album on its usual path for small catalogs."""
    return any(a.get('status') == 'needs_review' for a in audits) or all(
        len((a.get('details') or {}).get('release-list') or ()) > LARGE_CATALOG for a in audits)


def _supplied_order(inputs):
    """A complete local sequence can confirm a result, never assign a file."""
    order = {}
    for path, (row, *_) in inputs.items():
        for field in ('disc_number', 'disc_total', 'track_total', 'track_number'):
            values = row.get(field) or ()
            if not values and field != 'track_number':
                continue
            if len(values) != 1 or not isinstance(values[0], str):
                return {}
            number, sep, total = values[0].partition('/')
            expected = 1 if field.startswith('disc') else len(inputs)
            if sep and lookup._positive_integer(total) != expected:
                return {}
            number = lookup._positive_integer(number)
            if field == 'track_number':
                order[path] = (1, number)
            elif number != expected:
                return {}
    if set(order.values()) != {(1, i+1) for i in range(len(inputs))}:
        return {}
    return order


def _groups(inputs, ids, region):
    """Group repeated retail releases by the recording nominated for EACH file.

    A shared album name isn't a group. Ambiguous nominations, unknown status,
    extra tracks and disc hints get their own full checks.
    """
    nominations = defaultdict(lambda: defaultdict(set))
    ranks = {}
    for path, (_, _, choices, _) in inputs.items():
        for recording, hit in choices.items():
            for summary in hit['details'].get('release-list') or ():
                if not isinstance(summary, dict) or summary.get('id') not in ids:
                    continue
                rid = summary['id']
                ranks[rid] = min(ranks.get(rid, 2), mixie_config.region_rank(summary, region))
                if (summary.get('status') != 'Official'
                        or summary.get('medium-list') or str(summary.get('medium-count', 1)) != '1'
                        or lookup._positive_integer(summary.get('track-count', len(inputs))) != len(inputs)):
                    nominations[rid][path].add(None)
                    continue
                nominations[rid][path].add((
                    recording, match.album_key(summary.get('title')), labels.name_key(review._credit(summary)),
                    match.words(summary.get('disambiguation')), summary.get('release_type'),
                ))

    groups = defaultdict(list)
    for rid in sorted(ids, key=lambda key: (ranks.get(key, 2), key)):
        rows = nominations[rid]
        if all(rows[p] and None not in rows[p] for p in inputs):
            forced = lookup.unique_track_assignment({p: {item[0] for item in rows[p]} for p in inputs})
            if forced and all(inputs[p][2][recording]['status'] == 'verified' for p, recording in forced.items()):
                key = tuple(frozenset(rows[p]) for p in inputs)
                groups[key].append(rid)
                continue
        groups[()].append(rid)
    for key, members in groups.items():
        if key and len(members) >= 3:
            yield members
        else:
            for rid in members:
                yield [rid]


def _confirms_order(order, inputs, mapped, meta):
    """Only skip sibling lookups if the release agrees with the supplied files."""
    edition = match.edition_key(meta)
    for path, proof in mapped.items():
        if proof['slot'] != order.get(path):
            return False
        row, _, hits, _ = inputs[path]
        record = hits[proof['ids'][0]]['details']
        # A marker discovered only on a detailed lookup means the summaries
        # aren't reliable enough to stand in for the other pressings.
        if any(match.edition_key(summary) != edition for summary in record['release-list']
               if isinstance(summary, dict) and summary.get('id') == meta['release_id']):
            return False
        old, new = row['title'][0], proof['title']
        if old != new:
            if (match.words(new) != match.words(record['title'])
                    or not match.close_words(match.words(old), match.words(new))):
                return False
    return True


def _signature(inputs, meta, slots, mapped):
    """Separate output agreement from the stronger proof required for omissions."""
    sequence, printed_labels, recordings = {}, [], []
    ratings = set()
    for path, proof in sorted(mapped.items()):
        pos = proof['slot']
        track = slots[pos]
        record = inputs[path][2][track['recording_id']]['details']
        printed = dict(title=track['title'], disambiguation=track.get('recording_disambiguation') or '')
        credit, performer = review._credit(track), review._credit(record)
        recordings.append(track['recording_id'])
        printed_labels.append((match.words(track['title']), labels.name_key(credit)))
        version = match.version_key(record)
        ratings.update(version[0] & match.RATINGS)
        sequence[path] = (
            pos, proof['title'], match.printed_key(track['title'], record['title']),
            match.credit_key(credit, performer),
            match.words(record['title']), labels.name_key(performer),
            lookup._positive_integer(record.get('length')), version, match.version_key(printed),
        )
    raw = tuple(printed_labels), match.edition_key(meta)
    return (sequence, match.edition_key(meta, ratings)), raw, tuple(recordings)


def resolve(album, audits):
    """Accept one unambiguous musical sequence across the named, official releases."""
    if len(audits) < 3 or not worth_checking(audits.values()):
        return {}, []
    artist = defaults.album_artist(album['tracks'])
    if labels.name_key(artist) in ((), ('various', 'artists'), ('unknown',), ('unknown', 'artist')):
        return {}, []
    inputs, ids = _inputs(album, audits)
    if not ids or (len(ids) <= LARGE_CATALOG and all(item[3] for item in inputs.values())):
        return {}, []
    name = match.album_key(album['album'])
    region = mixie_config.load()['release_region']
    order = _supplied_order(inputs)
    answers, raw_labels, recordings = [], set(), set()
    agreed = None
    checked = 0
    for group in _groups(inputs, ids, region):
        for rid in group:
            checked += 1
            if checked > lookup.MAX_RELEASE_EVALUATIONS:
                return {}, []
            reference = next(delivery._references([rid], expected_size=len(inputs)), None)
            if not reference:
                continue
            _, meta, slots = reference
            if (meta.get('release_type') not in ('Album', 'EP')
                    or not match.same_album(name, match.album_key(meta['album']))
                    or not labels._credit_agrees(artist, meta['album_artist'], {})):
                continue
            mapped = _map(inputs, slots)
            if not mapped:
                continue
            signature, raw, exact = _signature(inputs, meta, slots, mapped)
            raw_labels.add(raw)
            recordings.add(exact)
            # Establish this across the entire set. Pairwise matches through
            # a third release cannot explain a missing guest or rating.
            if ((agreed is not None and signature != agreed)
                    or (len(raw_labels) > 1 and len(recordings) > 1)):
                return {}, []
            agreed = signature
            answers.append((mixie_config.region_rank(meta, region), rid, mapped))
            # Never claim that skipped IDs matched.
            if len(group) > 1 and _confirms_order(order, inputs, mapped, meta):
                break
    if not answers:
        return {}, []
    answers.sort()
    return answers[0][2], [rid for _, rid, _ in answers]
