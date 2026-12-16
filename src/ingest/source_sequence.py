"""Keep an owned, fully numbered album when the catalog supplies too many hits.

This route corroborates the *existing* labels and order. It never assigns
recording IDs, claims a particular pressing or moves a song to another slot.
"""
from collections import Counter
from pathlib import Path
import re

import lookup
import mixie_album_defaults as defaults
import mixie_delivery_context as delivery
import mixie_edition_labels as versions
import mixie_recording_tags as labels
import review
import tag
from ingest import album_match, edition_match as match


def _one(row, field):
    values = row.get(field) or ()
    return values[0].strip() if len(values) == 1 and isinstance(values[0], str) else ''


def positions(rows):
    """Validate all local positions before using disc sizes as a search hint."""
    result = {}
    for row in rows:
        disc = _one(row, 'disc_number') if row.get('disc_number') else '1'
        track = _one(row, 'track_number')
        if not all(re.fullmatch(r'\d{1,4}(?:/\d{1,4})?', v) for v in (disc, track)):
            return {}
        pos = tuple(int(v.split('/')[0]) for v in (disc, track))
        if min(pos) < 1 or pos in result:
            return {}
        result[pos] = row
    sizes = Counter(d for d, _ in result)
    if (set(sizes) != set(range(1, len(sizes)+1))
            or any(n > sizes[d] for d, n in result)):
        return {}
    for (disc, _), row in result.items():
        values = {k: row.get(k) or () for k in ('track_number','disc_number','disc_total','track_total')}
        if (any(not isinstance(v, str) or not re.fullmatch(r'\d{1,4}', v.strip()) or not int(v)
                for key in ('track_total', 'disc_total') for v in values[key])
                or len(sizes) > 1 and not row.get('disc_number')
                or tag.get_disc_totals(values) - {len(sizes)}
                or tag.get_track_totals(values) - {sizes[disc], len(rows)}):
            return {}
    return result


def layout(rows):
    counts = Counter(d for d, _ in positions(rows))
    return tuple(counts[d] for d in sorted(counts))


def edition_ids(rows, audits, evaluations):
    """Rank already evaluated lists before spending more calls on edition metadata."""
    complete = []
    for entry in evaluations:
        tracks = entry.get('tracklist') or ()
        if not entry.get('release_id') or not getattr(tracks, 'complete', True):
            continue
        if len(rows) == 1:
            complete.append(entry)
        else:
            discs = delivery.audio_discs(tracks)
            if len(discs) == len(rows):
                complete.append(dict(entry, tracklist=discs))
    local = positions(rows)
    if len(complete) > 1 and len(local) >= 3:
        by_path = {Path(a['path']).resolve(): a.get('evidence') or {} for a in audits if a.get('path')}
        evidence = {pos: by_path.get(Path(row['path']).resolve(), {}) for pos, row in local.items()}

        def rank(evaluation):
            votes = timed = 0
            for track in evaluation['tracklist']:
                pos = tuple(lookup._positive_integer(track.get(k)) for k in ('disc', 'number'))
                if pos not in evidence:
                    return -1, -1
                item = evidence[pos]
                votes += track.get('recording_id') in (item.get('candidates') or {})
                duration = (item.get('fingerprint') or {}).get('duration')
                length = lookup._positive_integer(track.get('length'))
                if length and isinstance(duration, (int, float)) and abs(1000*duration-length) <= match.ROUNDING_MS:
                    timed += 1
            return votes, timed
        complete.sort(key=rank, reverse=True)
    return [e['release_id'] for e in complete]


# Remove display suffixes only from the discovery key. An album's version,
# tracks, disc layout and credited artist still have to pass separate checks.
_SUFFIX = re.compile(r'\s*[\[(](?=[^\])]*\b(?:deluxe|bonus|edition|expanded|remaster(?:ed)?|single|live)\b)'
                     r'[^\])]+[\])]\s*$', re.I)
_LIVE = re.compile(r'(?:^live\s+(?:at|in|from|on)\b|[\[(–:—-]\s*live\b)', re.I)
_SPATIAL = re.compile(r'(?:dolby atmos|360 reality audio|(?:\d{4} )?5\.1(?: dts)?)'
                      r'(?: (?:mix|version))?', re.I)
_SOUNDTRACK = re.compile(r'\s*[\[(]from\s+["“][^"”]+["”](?:\s+soundtrack)?[\])]\s*$', re.I)


def album_base(title):
    return _SUFFIX.sub('', title).strip()


def _same_album(source, meta):
    album = meta['album']
    if (meta.get('release_type') == 'Single' and _SOUNDTRACK.search(album)
            and match.words(album_base(source)) == match.words(_SOUNDTRACK.sub('', album))):
        return True
    if match.same_album(match.album_key(source), match.album_key(album)):
        return True
    # The debut is sometimes filed as Artist I and printed simply as Artist.
    if (match.words(source) == match.words(album) + ('i',)
            and match.words(album) == match.words(meta['album_artist'])):
        return True
    return bool(album_base(source) and match.same_album(
        match.album_key(album_base(source)), match.album_key(album_base(album))))


def _song(title):
    base = labels._base_title(title)
    base = re.sub(r'\bms\.\s+', 'Miss ', base, flags=re.I)
    # A bonus-track label describes the package. Other parenthetical song
    # words remain significant unless they describe a version checked below.
    def remove(m):
        return '' if (labels._VERSION.search(m[1])
                      or re.fullmatch(r'bonus(?: track)?', m[1], re.I)) else m[0]
    return match.words(re.sub(r'\s*[\[(]([^()\[\]]+)[\])]', remove, base))


def _same_title(a, b):
    left, right = _song(a), _song(b)
    if not left or not right:
        return False
    first, second = ''.join(left), ''.join(right)
    return (match.close_words(left, right) or len(first) >= 6 and first == second
            or min(len(first), len(second)) >= 8 and match.close_words((first,), (second,))
            or labels.same_song_label(a, b))


def _dated_title(local, record):
    """The year in 'Title (2021)' may be printed as a recording qualifier."""
    suffix = re.fullmatch(r'(.+?)\s*\(((?:19|20)\d\d)\)', local)
    return bool(suffix and match.words(suffix[1]) == match.words(record.get('title'))
                and match.words(record.get('disambiguation')) in ((suffix[2],), (suffix[2], 'version')))


def _masked_title(local, track):
    """A censored printed word needs the full title on the very same recording."""
    printed = track['title']
    if '*' not in printed or match.words(local) != match.words(track.get('recording_title')):
        return False
    parts = re.split(r'\*+', printed)
    return len(parts) == 2 and bool(re.fullmatch(re.escape(parts[0]) + r'\w+' + re.escape(parts[1]), local, re.I))


def _same_session(local, printed):
    """Match a dated broadcast when the printed credit omits 'live on BBC'."""
    parts = [re.fullmatch(r'(.+?)\s*\(([^()]+)\)', text) for text in (local, printed)]
    if not all(parts) or match.words(parts[0][1]) != match.words(parts[1][1]):
        return False
    a, b = (match.words(part[2]) for part in parts)
    if 'live' not in a or 'bbc' not in a or not any(re.fullmatch(r'(?:19|20)\d\d', v) for v in a):
        return False
    return tuple(v for v in a if v not in ('live','on','bbc')) == tuple(v for v in b if v != 'bbc')


def _flags(record):
    disambiguation = (record.get('disambiguation') or '').strip()
    title = re.sub(r'\s*\(original (?:stereo )?studio mix\)$', '', record.get('title') or '', flags=re.I)
    record = dict(record, title=title)
    if disambiguation.casefold() in ('original studio mix', 'original stereo studio mix',
                                     'album version', 'original version'):
        record = dict(record, disambiguation='')
    flags = set(match.version_key(record)[0])
    if flags & match.RATINGS:
        flags.discard('edit')
    return flags


def _performance(source, candidate, concert):
    """An ordinary studio song cannot acquire a live, demo or remix label."""
    local = _flags(source)
    remote = _flags(candidate)
    if concert:
        local.add('live')
    if not local & match.RATINGS:
        remote -= match.RATINGS
    if remote - local:
        return False
    if local & remote & {'remaster', 'remix', 'mix', 'edit'} and versions._conflicting_version(source, candidate):
        # A trailing year can be missing on a mix. Two different years are significant.
        def description(record):
            return match.words(' '.join(versions._version_parts(record)))
        a, b = sorted((description(source), description(candidate)), key=len)
        if not ('mix' in local and a and b[:-1] == a and re.fullmatch(r'(?:19|20)\d\d', b[-1])):
            return False
    if 'live' in local & remote:
        def years(record):
            return set(re.findall(r'\b(?:19|20)\d\d\b', ' '.join(versions._version_parts(record))))
        if years(source) and years(candidate) and years(source).isdisjoint(years(candidate)):
            return False
    return True


def _credit(artist, record):
    credit = review._credit(record)
    def performers(text):
        return tuple(map(labels.name_key, re.split(r',\s+|\s+(?:feat\.?|ft\.?|featuring)\s+', text, flags=re.I)))
    return bool(credit and (labels._credit_agrees(artist, credit, record)
                            or performers(artist) == performers(credit)
                            or labels.name_key(artist) == labels.name_key(credit)))


def confirmed_live_label(row, audit, track):
    """A printed venue may be stored in the recording note instead of the title."""
    title = _one(row, 'title')
    live = re.fullmatch(r'(.+?)\s*\(live(?:\s+(?:in|at|from)\s+([^,)]+)[^)]*)?\)', title, re.I)
    if not live or match.words(title) != match.words(track['title']):
        return False
    evidence = delivery._audio(audit, cue=True)
    if not evidence or evidence[2] != track['recording_id']:
        return False
    note = (audit.get('details') or {}).get('disambiguation') or ''
    if ('live' not in match.words(note)
            or live[2] and not set(match.words(live[2])).issubset(match.words(note))):
        return False
    return evidence[2] in (_witness(row, evidence, track, False) or ())


def _witness(row, evidence, track, concert, *, exact_times=False, padded=False):
    duration, candidates, anchor = evidence
    title, artist = _one(row, 'title'), _one(row, 'artist')
    source = {'title': title}
    printed = {'title': track['title'], 'disambiguation': track.get('recording_disambiguation') or ''}
    length = lookup._positive_integer(track.get('length') or track.get('recording_length'))
    masked = _masked_title(title, track)
    broadcast = _same_session(title, track['title'])
    if broadcast:
        source = {'title': track['title'], 'disambiguation': 'live'}
        if _flags(printed) == {'mono'}:
            source['disambiguation'] = 'live mono'
    # Some compilations list the full song's exact duration but attach a
    # much shorter radio edit's ID. That ID cannot describe this file.
    generic = lookup._positive_integer(track.get('recording_length'))
    wrong_edit = (exact_times and generic and generic + 10000 < length
                  and _flags(printed) == {'edit'} and not _flags({'title':track['title']}))
    if wrong_edit:
        printed = {'title': track['title']}
    if (not length or (not padded and abs(duration * 1000 - length) > 3000)
            or not _credit(artist, track)
            or not (masked or broadcast or _same_title(title, track['title']) or _dated_title(title, printed))
            or not _performance(source, {'title': track['title']}, concert)):
        return None
    # Sometimes the recording ID on every matching edition describes the
    # original label's remix. This can support a plain printed song name only
    # when we actually heard that ID and neither title specifies another mix.
    annotation = _flags(printed) - _flags(source) - match.RATINGS
    live_bonus = (annotation == {'live'} and re.search(r'\(bonus(?: track)?\)$', title, re.I)
                  and abs(duration * 1000 - length) <= match.ROUNDING_MS)
    annotated = ((annotation in ({'remix'}, {'instrumental'}) or live_bonus)
                 and not _flags(source) and not _flags({'title': track['title']}))
    if not annotated and not _performance(source, printed, concert):
        return None
    if padded and anchor and anchor != track['recording_id']:
        # The same mix can have a second catalog ID without its year. The
        # independently timed hit must still support every supplied label.
        accepted = next(hit['details'] for hit in candidates if hit['recording_id'] == anchor)
        if (not _credit(artist, accepted) or not _same_title(title, accepted.get('title') or '')
                or _flags(source) != _flags(accepted) or not _performance(source, accepted, concert)):
            return None
        anchor = None
    hits = []
    for hit in candidates:
        direct = hit['recording_id'] == track['recording_id']
        if (((masked or broadcast or padded) and not direct) or (wrong_edit and direct)
                or (anchor and hit['recording_id'] != anchor)):
            continue
        if padded:
            if hit['reasons'] != ['duration_conflict'] or hit['duration_difference'] > 6:
                continue
        elif hit['status'] != 'verified' and not (direct and album_match._edge(hit, track, duration)):
            continue
        record = hit['details']
        if not record or not record.get('title') or not (
                _same_title(title, record['title']) or (direct and _dated_title(title, record))
                or (broadcast and _same_title(track['title'], record['title']))):
            continue
        guest = labels._FEATURE.search(review._credit(record) or '')
        if not (_credit(artist, record) or direct and guest and match.words(guest[1]) == match.words(artist)):
            continue
        if (direct and exact_times and _flags(source) == {'edit'}
                and match.words(title) == match.words(track['title'])
                and _flags(record) == {'remix', 'edit'} and re.search(r'remix/edit', record['title'], re.I)):
            record = printed
        if annotated:
            if not direct or _flags(record) != annotation or versions._conflicting_version(printed, record):
                continue
            if live_bonus and hit['duration_difference'] > delivery.TIGHT_SECONDS:
                continue
        elif not _performance(source, record, concert):
            continue
        if _flags(source) - (_flags(record) | _flags(printed)) and not broadcast:
            continue
        if concert and 'live' not in _flags(record) | _flags(printed):
            continue
        hits.append(hit)
    if not hits:
        return None
    # A competing, equally timed rendition with the same credit needs
    # listening. A spatial release off the chosen tracklist is not a reason
    # to rename an otherwise corroborated standard stereo performance.
    for hit in candidates:
        if hit in hits or hit['status'] != 'verified' or hit['duration_difference'] > delivery.TIGHT_SECONDS:
            continue
        other = hit['details']
        if (_SPATIAL.fullmatch((other.get('disambiguation') or '').strip())
                or _flags(other) == {'remaster'} and 'remaster' not in _flags(source)):
            continue
        if (_credit(artist, other) and other.get('title') and _same_title(title, other['title'])
                and (annotated or not _performance(source, other, concert))):
            return None
    return {hit['recording_id'] for hit in hits}


def _quiet_slot(row, audit, track, candidates):
    """Keep the label on a no-hit file only inside a tightly timed album."""
    ev = audit['evidence']
    if not ev.get('complete') or ev.get('errors'):
        return False
    title, artist = _one(row, 'title'), _one(row, 'artist')
    title = _SOUNDTRACK.sub('', title)
    guests = re.split(r'\s+&\s+', review._credit(track) or '')
    if (not (_credit(artist, track) or match.words(artist) in map(match.words, guests))
            or match.words(title) != match.words(track['title'])
            or _flags({'title': title}) or _flags({'title': track['title'],
                                                 'disambiguation': track.get('recording_disambiguation')})):
        return False
    for hit in candidates:
        if 'low_confidence' in hit['reasons']:
            continue
        record = hit['details']
        if (hit['reasons'] != ['duration_conflict'] or not _credit(artist, record)
                or _flags(record) or match.words(record.get('title')) != match.words(title)):
            return False
    return True


def _printed_hit(row, track, evidence):
    """A fully timed compilation may print both artists on a collaboration."""
    _, candidates, anchor = evidence
    title = match.words(_SOUNDTRACK.sub('', _one(row, 'title')))
    artist = _one(row, 'artist')
    credit = review._credit(track) or ''
    guests = re.split(r'\s+&\s+', credit)
    if (not title or not match.words(artist) or title != match.words(track['title'])
            or not (_credit(artist, track) or match.words(artist) in map(match.words, guests))
            or _flags({'title': _one(row, 'title')})
            or _flags({'title': track['title'], 'disambiguation': track.get('recording_disambiguation')})):
        return None
    def key(name):
        return ''.join(match.words(name))
    credited = {key(name) for name in guests + [credit]} - {''}
    hits = set()
    for hit in candidates:
        if hit['status'] != 'verified':
            continue
        record = hit['details']
        name = match.words(_SOUNDTRACK.sub('', record.get('title') or ''))
        if name != title or key(review._credit(record)) not in credited:
            continue
        if _flags(record):
            if hit['duration_difference'] <= delivery.TIGHT_SECONDS:
                return None
            continue
        if hit['recording_id'] == track['recording_id'] or len(guests) > 1:
            hits.add(hit['recording_id'])
    return hits if hits and (not anchor or anchor in hits) else None


def _context_slot(row, track, evidence, catalog, exact_times):
    """Resolve an isolated conflict without assigning the catalog's recording ID.

    Only the caller can establish the rest of the album. Return the actual
    supporting candidates and the kind of exception for its album-wide limits.
    """
    duration, candidates, anchor = evidence
    local, artist = _one(row, 'title'), _one(row, 'artist')
    printed = {'title': track['title'], 'disambiguation': track.get('recording_disambiguation')}
    length = lookup._positive_integer(track.get('length'))
    rid = track['recording_id']
    direct = next((c for c in candidates if c['recording_id'] == rid), None)
    if not direct or not length or not match.words(local) or not _credit(artist, track):
        return None
    delta = abs(duration - length / 1000)
    record = direct.get('details') or {}
    same = match.words(local) == match.words(track['title'])
    plain = not (_flags({'title': local}) or _flags(printed) or _flags(record))
    named = _credit(artist, record) and match.words(record.get('title')) == match.words(local)
    if same and plain and named:
        if (direct['status'] == 'verified' and (not anchor or anchor == rid)
                and delta <= 1 and direct['duration_difference'] <= 1):
            # Only a competing, off-list mix or instrumental can explain
            # this veto. Never override a live, demo or other marked take.
            rivals = [c for c in candidates if c['status'] == 'verified'
                      and c['duration_difference'] <= delivery.TIGHT_SECONDS
                      and _credit(artist, c['details']) and _same_title(local, c['details'].get('title') or '')
                      and _flags(c['details'])]
            if rivals and all(c['recording_id'] not in catalog and _flags(c['details']) in (
                    {'instrumental'}, {'mix'}, {'remaster'}) for c in rivals):
                return {rid}, 'alternate'
        if direct['reasons'] == ['duration_conflict'] and direct['duration_difference'] <= 10:
            if (not anchor and delta <= min(10, duration / 10)
                    and all(c is direct or 'low_confidence' in c['reasons'] for c in candidates)):
                return {rid}, 'length'
            if exact_times and anchor and anchor not in catalog:
                other = next(c for c in candidates if c['recording_id'] == anchor)
                if (other['details'].get('title') and _credit(artist, other['details']) and not _flags(other['details'])
                        and not _same_title(local, other['details']['title'])
                        and other['duration_difference'] > 1 and direct['score'] >= other['score']):
                    return {rid}, 'length'

    # A compilation can attribute the right title to a longer version.
    # Preserve an independently heard, explicitly named local edit only.
    edit = re.sub(r'\bedit\)$', 'version)', local, flags=re.I)
    if (direct['reasons'] != ['duration_conflict'] or delta <= 3 or delta > 30
            or not _credit(artist, record) or match.words(record.get('title')) != match.words(track['title'])
            or not (same and plain or edit != local and match.words(edit) == match.words(track['title'])
                    and _flags({'title': local}) == {'edit'} and not _flags(printed))):
        return None
    hits = {c['recording_id'] for c in candidates if c['status'] == 'verified'
            and c['duration_difference'] <= 2 and c['recording_id'] not in catalog
            and _credit(artist, c['details']) and match.words(c['details'].get('title')) == match.words(local)
            and _flags(c['details']) == _flags({'title': local})}
    if len(hits) == 1 and (not anchor or anchor in hits):
        return hits, 'local'
    return None


def _bonus_disc_offsets(local, slots, evidence):
    """Recognize a consistent inter-track gap across one complete bonus disc.

    Every track before the last must be shorter by the same 3–5 seconds
    within catalog rounding. Never adjust the files or fingerprint times.
    """
    padded = set()
    for disc in {d for d, _ in local if d > 1}:
        positions = sorted(p for p in local if p[0] == disc)
        if len(positions) < 5:
            continue
        offsets = []
        for pos in positions:
            track = slots[pos]
            length = lookup._positive_integer(track.get('length'))
            if (not length or match.words(_one(local[pos], 'title')) != match.words(track['title'])
                    or not any(hit['recording_id'] == track['recording_id'] for hit in evidence[pos][1])):
                break
            offsets.append(length - evidence[pos][0] * 1000)
        else:
            last = offsets.pop()
            if (abs(last) <= match.ROUNDING_MS and min(offsets) > 3000 and max(offsets) <= 5000
                    and max(offsets) - min(offsets) <= match.ROUNDING_MS):
                padded.update(positions[:-1])
    return padded


def corroborate(album, audits, release_ids):
    """Require a complete official sequence and independent support across the album."""
    rows = album['tracks']
    single = len(rows) == 1 and re.search(r'\(single\)$', album['album'], re.I)
    if (not release_ids or len(rows) < 3 and not single
            or not any(a.get('status') == 'needs_review' for a in audits.values())):
        return {}, []
    local = positions(rows)
    lead = defaults.album_artist(rows)
    if not local or not lead or labels.name_key(lead) in (('various', 'artists'), ('unknown',)):
        return {}, []
    evidence = {}
    for pos, row in local.items():
        path = Path(row['path']).resolve()
        audit = audits.get(path, {})
        if (row.get('local_release_id') or not _one(row, 'title') or not _one(row, 'artist')
                or match.words(_one(row, 'album')) != match.words(album['album'])
                or audit.get('status') not in ('preliminary_match', 'needs_review')):
            return {}, []
        # A hydration limit leaves some alternative candidates unexplored.
        # Only already verified hits can support retaining a supplied label.
        data = delivery._audio(audit, cue=True)
        if not data:
            return {}, []
        evidence[pos] = data

    concert = bool(_LIVE.search(album['album']))
    varied = len({round(e[0], 1) for e in evidence.values()}) >= 3
    for rid in list(dict.fromkeys(release_ids))[:versions.MAX_EDITIONS]:
        reference = next(delivery._references([rid], expected_size=len(rows), audio_only=True), None)
        if not reference:
            continue
        _, meta, slots = reference
        if (slots.keys() != local.keys() or not _same_album(album['album'], meta)
                or not (labels._credit_agrees(lead, meta['album_artist'], {})
                        or match.words(lead) and match.words(lead) == match.words(meta['album_artist']))
                or single and meta.get('release_type') != 'Single'
                or not concert and _LIVE.search(meta['album'])):
            continue
        catalog = {t['recording_id'] for t in slots.values()}
        if len(catalog) != len(rows):
            continue
        # No-hit exceptions need a complete album, precise printed lengths
        # for every position and direct audio matches for at least 75%.
        exact_times = len(rows) >= 8 and not concert and varied and all(
            abs(evidence[pos][0] * 1000 - (lookup._positive_integer(t.get('length')) or 0))
            <= 1000 * delivery.TIGHT_SECONDS for pos, t in slots.items())
        padded = _bonus_disc_offsets(local, slots, evidence)
        hits = {}
        gaps = 0
        exceptions = Counter()
        for pos, row in local.items():
            choices = _witness(row, evidence[pos], slots[pos], concert,
                               exact_times=exact_times, padded=pos in padded)
            if not choices and exact_times:
                choices = _printed_hit(row, slots[pos], evidence[pos])
            if not choices and not concert and varied and len(rows) >= 7:
                result = _context_slot(row, slots[pos], evidence[pos], catalog, exact_times)
                if result:
                    choices, reason = result
                    exceptions[reason] += 1
            if not choices:
                audit = audits[Path(row['path']).resolve()]
                duration, candidates, _ = evidence[pos]
                track = slots[pos]
                # Weak nominations can fill at most two positions. The
                # remaining songs must all support their own recording IDs.
                named = (len(rows) >= 10 and not concert and gaps < 2
                         and abs(duration*1000 - (lookup._positive_integer(track.get('length')) or 0)) <= match.ROUNDING_MS
                         and any(c['recording_id'] == track['recording_id'] and (c['score'] or 0) >= .93
                                 for c in candidates))
                if not (exact_times or named) or not _quiet_slot(row, audit, track, candidates):
                    break
                gaps += 1
            hits[pos] = choices or set()
        if hits.keys() != slots.keys():
            continue
        # Keep audio separate from filing. Duplicate recordings at different
        # positions or too few direct release hits need the normal evaluator.
        direct = {t['recording_id'] for pos, t in slots.items() if t['recording_id'] in hits[pos]}
        if len(direct) * 3 < 2 * len(rows) or (gaps and len(direct) * 4 < 3 * len(rows)):
            continue
        if gaps and not exact_times and len(direct) != len(rows) - gaps:
            continue
        if exceptions:
            strong = len(direct) - exceptions['alternate'] - exceptions['length']
            if (strong * 4 < 3 * len(rows) or exceptions['length'] > 1 or exceptions['alternate'] > 1
                    or exceptions['alternate'] and len(direct) != len(rows)
                    or exceptions['local'] and (len(rows) < 12 or exceptions['local'] > 2
                                                or strong * 5 < 4 * len(rows))):
                continue
        if sum(map(len, hits.values())) != len(set().union(*hits.values())):
            continue
        if any(ids & catalog and slots[pos]['recording_id'] not in ids for pos, ids in hits.items()):
            continue
        return {Path(row['path']).resolve(): dict(
            slot=pos, title=_one(row, 'title'), artist=_one(row, 'artist'),
            printed_title=slots[pos]['title'], printed_credit_verified=True, timing_only=not hits[pos],
        ) for pos, row in local.items()}, [rid]
    return {}, []
