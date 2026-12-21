"""Resolve track labels from a complete fingerprint lookup without choosing an edition."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re

import audio
import lookup
import mixie_versions as mastering
from mixie_cue import name_key
import review
import tag


SOURCE = 'audio_recording_labels'
EMPTY_SINGLE_SEARCH = object()
_FEATURE = re.compile(r'\s+(?:feat\.?|ft\.?|featuring)\s+(.+)$', re.I)
_TITLE_FEATURE = re.compile(r'\s*[\[(](?:feat\.?|ft\.?|featuring)\s+([^\[\]()]+)[\])]$', re.I)
_ORIGIN = re.compile(r'''\s*[\[(]from\s+["“][^"”\r\n]+["”][\])]$''', re.I)
_VERSION = re.compile(r'\b(?:live|remix|acoustic|instrumental|demo|edit|mix|extended|'
                      r'remaster(?:ed)?|mono|stereo|karaoke|re[- ]record(?:ed|ing)?|'
                      r'song only|clean|explicit|sped up|slowed(?: down)?|cover|unplugged|reprise|rehearsal|dub|version|take)\b', re.I)


def _words(value):
    return tuple(re.findall(r'[^\W_]+', tag._normalize_label(value)))


def _base_title(value):
    return _TITLE_FEATURE.sub('', _ORIGIN.sub('', value)).strip()


def _versions(details):
    title = _base_title(details['title'])
    qualifiers = re.findall(r'\(([^()]*)\)|\[([^\[\]]*)\]|\s[-–—]\s(.+)$', title)
    parts = [part for group in qualifiers for part in group if part]
    parts.append(details.get('disambiguation') or '')
    result = set()
    for part in parts:
        if not isinstance(part,str) or not _VERSION.search(part):
            continue
        _, marker = mastering.master('Track ('+part+')')
        key = mastering.master_key(marker) if marker else _words(part)
        if key not in (('album','version'),('original','version')):
            result.add(key)
    return result


def _credit_agrees(source, canonical, details):
    if tag._normalize_label(source) == tag._normalize_label(canonical) or tag.joint_credit_equivalent(source, canonical):
        return True
    source_guest, target_guest = _FEATURE.search(source), _FEATURE.search(canonical)
    if source_guest and target_guest and _words(source_guest[1]) != _words(target_guest[1]):
        return False
    old = source[:source_guest.start()] if source_guest else source
    new = canonical[:target_guest.start()] if target_guest else canonical
    if tag._normalize_label(old) == tag._normalize_label(new):
        return True
    credits = details.get('artist-credit', [])
    # Only a single credited performer can assert a name alias for this comparison.
    if not isinstance(credits, list) or len(credits) != 1 or not isinstance(credits[0], dict):
        return False
    artist = credits[0].get('artist')
    if not isinstance(artist, dict):
        return False
    names = [credits[0].get('name'), artist.get('name'), artist.get('sort-name')]
    names.extend(row.get('alias') or row.get('name') for row in (artist.get('alias-list') or ())
                 if isinstance(row, dict))
    aliases = {tag._normalize_label(name) for name in names if isinstance(name, str) and name.strip()}
    return {tag._normalize_label(old), tag._normalize_label(new)} <= aliases


def _named_releases(details, album):
    return {release['id'] for release in details.get('release-list') or ()
            if isinstance(release, dict) and isinstance(release.get('id'), str) and release['id']
            and isinstance(release.get('title'), str)
            and tag._normalize_label(release['title']) == tag._normalize_label(album)}


def official_single(proof, album):
    """Corroborate an unmarked eponymous single using existing bounded, cached catalog calls."""
    if not proof or _words(album) != _words(proof['title']):
        return None
    for release_id in proof['named_releases'][:3]:
        try:
            metadata = lookup.get_release_metadata(release_id)
            if (metadata.get('release_id') != release_id or metadata.get('release_type') != 'Single'
                    or metadata.get('status') != 'Official'
                    or tag._normalize_label(metadata.get('album')) != tag._normalize_label(album)
                    or tag._normalize_label(metadata.get('album_artist')) != tag._normalize_label(proof['artist'])):
                continue
            tracks = lookup.get_release_tracklist(release_id)
        except (OSError, ValueError, RuntimeError, lookup.musicbrainzngs.MusicBrainzError):
            continue
        if getattr(tracks, 'complete', False) and len(tracks) == 1:
            track = tracks[0]
            if (str(track.get('disc')) == '1' and str(track.get('number')) == '1'
                    and track.get('recording_id') in proof['ids']
                    and _words(track.get('title') or '') == _words(proof['title'])):
                return release_id
    return None


def _audio_candidates(audit):
    evidence = audit.get('evidence') or {}
    assessment = audit.get('assessment') or {}
    if (evidence.get('complete') is not True or evidence.get('lookup_state') != 'complete'
            or evidence.get('errors') or assessment.get('complete') is not True
            or assessment.get('errors') or assessment.get('release_id')):
        return None
    try:
        fingerprint = audio._validated_fingerprint(evidence.get('fingerprint'))
    except ValueError:
        return None
    scores, errors = audio._parse_candidates(evidence.get('matches'))
    recordings = evidence.get('recordings')
    if errors or scores != evidence.get('candidates') or not isinstance(recordings, dict):
        return None
    checked = audio.assess_recording_candidates(fingerprint, scores, recordings)
    viable = [row for row in checked['candidates'] if not
              {'low_confidence', 'duration_conflict'}.intersection(row['reasons'])]
    if any(row['status'] != 'verified' and row['reasons'] != ['recording_duration_unavailable']
                         for row in viable):
        return None
    return viable, fingerprint['duration']


_EDIT = re.compile(r'\b(?:edit(?:ed)?|version|song only)\b', re.I)
_OTHER_TAKE = re.compile(r'\b(?:live|remix|acoustic|instrumental|demo|extended|karaoke|'
                         r'remaster(?:ed)?|cover|dub|rehearsal|sped|slowed|mono|stereo|'
                         r're[- ]record(?:ed|ing)?|mix|take)\b', re.I)


def _edit_labels(title, record, album):
    """Compare ordinary editorial labels without losing an explicit source qualifier."""
    version = _versions(record)
    local = _versions({'title': title})
    if version == local:
        return record['title'], False
    qualifiers = [' '.join(tokens) for tokens in version | local]
    if any(_OTHER_TAKE.search(part) or not _EDIT.search(part) for part in qualifiers):
        return None, False
    name = record['title']
    if same_song_label(_base_title(title), _base_title(name)):
        return name, False
    # The catalog sometimes describes a song-only release as just an edit.
    shortened = re.sub(r'\s*[\[(]song only[\])]$', '', title, flags=re.I)
    if shortened != title and version and _words(shortened) == _words(name):
        return title, False
    # A renamed edit may credit the original song explicitly in its subtitle.
    # Two different labelled years alone never establish that relationship.
    if _EDIT.search(album):
        caption = re.search(r'[\[(]([^()\[\]]+?)[\])]$', name)
        if caption and _EDIT.search(caption[1]):
            original = re.sub(r'\b(?:19\d{2}|20\d{2}|edit(?:ed)?|version)\b', ' ', caption[1], flags=re.I)
            candidate_key = ''.join(name_key(original))
            if len(candidate_key) >= 5 and candidate_key == ''.join(name_key(_base_title(title))):
                return name, True
    return None, False


def supported_source_credit(audit, title, artist, album_artist):
    """Break a performer tie for display tags only, without choosing a recording ID."""
    if (not album_artist or tag._normalize_label(artist) != tag._normalize_label(album_artist)
            or name_key(artist) in ((), ('various', 'artists'), ('unknown',))
            or audit.get('status') != 'needs_review'
            or (audit.get('assessment') or {}).get('status') != 'conflicting'):
        return False
    checked = _audio_candidates(audit)
    if not checked or len(checked[0]) < 2:
        return False

    # The source must have a verified hit of its own. A soundtrack parenthesis
    # can explain the competing title, but an edit, guest or other song cannot.
    matches, rivals = [], []
    source_version = _versions({'title': title})
    for hit in checked[0]:
        record = hit['details']
        name, credit = record.get('title'), review._credit(record)
        if (hit['status'] != 'verified' or not isinstance(name, str) or not credit
                or _versions(record) != source_version
                or tag._normalize_label(_ORIGIN.sub('', name)) != tag._normalize_label(_ORIGIN.sub('', title))):
            return False
        if tag._normalize_label(credit) == tag._normalize_label(artist):
            if tag._normalize_label(name) == tag._normalize_label(title):
                matches.append(hit)
        else:
            rivals.append(hit)

    # Don't let rounding on a whole-second catalog duration decide a close tie.
    # One and the same source hit must win on timing and at least tie on score.
    if not rivals:
        return False
    for match in matches:
        if match['score'] < max(hit['score'] for hit in checked[0]):
            continue
        for rival in rivals:
            coarse = any(float(h['details']['length']) % 1000 == 0 for h in (match, rival))
            if rival['duration_difference'] - match['duration_difference'] <= (1.0 if coarse else .05):
                break
        else:
            return True
    return False


def supported_spelling(audit, title, artist):
    """Keep a printed contraction or demo label when the alternatives omit it."""
    demo = re.search(r'\s*\(demo\)$', title, re.I)
    if not demo and not re.search(r"in['’]$", title, re.I):
        return False
    checked = _audio_candidates(audit)
    if not checked or not checked[0]:
        return False

    def key(name):
        name = re.sub(r'\s*\(album version\)$', '', name, flags=re.I)
        return name_key(re.sub(r"in['’]$", 'ing', name, flags=re.I))

    exact = False
    for hit in checked[0]:
        record = hit['details']
        name = record.get('title')
        if (not name or not _credit_agrees(artist, review._credit(record) or '', record)
                or record.get('disambiguation')):
            return False
        if name_key(title) == name_key(name):
            exact |= hit['status'] == 'verified'
        elif demo:
            if (key(name) != key(title[:demo.start()]) or hit['status'] != 'verified'
                    or hit['duration_difference'] > .05):
                return False
        elif key(title) != key(name):
            return False
    return exact


def same_song_label(left, right):
    """Accept a shared full main title and a descriptive subtitle, never a different version."""
    if not all(isinstance(v, str) and v.strip() for v in (left, right)):
        return False
    left_key, right_key = name_key(left), name_key(right)
    if not left_key or not right_key:
        return left.strip() == right.strip()
    if left_key == right_key:
        return True
    def parts(title):
        match = re.fullmatch(r'(.+?)(?:\s*:\s*|\s+[-–—]\s+|\s+[(\[])([^():\[\]]+?)[)\]]?', title.strip())
        if not match:
            return name_key(title), ()
        return name_key(match[1]), name_key(match[2])
    a, b = parts(left), parts(right)
    if a[0] != b[0] or len(set(a[0])) < 2 or len(''.join(a[0])) < 7 or bool(a[1]) == bool(b[1]):
        return False
    qualifier = ' '.join(a[1] or b[1])
    return not (_VERSION.search(qualifier) or re.search(
        r'\b(?:part|pt|vol|volume|movement|medley|theme|suite|chapter|session|radio|alternate|alternative|'
        r'english|german|spanish|french|swedish|japanese|instrumental|feat|featuring|ft|ii|iii|iv|\d+)\b',
        qualifier, re.I))


_GUEST_TITLE = re.compile(r'\s*[\[(](?:with|feat\.?|ft\.?|featuring)\s+([^()\[\]]+)[\])]\s*$', re.I)
_GUEST_CREDIT = re.compile(r'\s+(?:with|feat\.?|ft\.?|featuring)\s+(.+)$', re.I)


def guest_key(name, credit):
    if not all(isinstance(value, str) and value.strip() and len(value) <= 500 and value.isprintable()
               for value in (name, credit)):
        return (), (), frozenset()
    named, credited = _GUEST_TITLE.search(name), _GUEST_CREDIT.search(credit)
    guests = {name_key(match[1]) for match in (named, credited) if match}
    return (name_key(_GUEST_TITLE.sub('', name)), name_key(_GUEST_CREDIT.sub('', credit)), frozenset(guests))


def _guest_labels(viable, title, artist, album):
    """Two catalog spellings credit the same guest in different fields."""
    source = guest_key(title, artist)
    if len(source[2]) != 1 or len(viable) < 2:
        return None
    releases, canonical = set(), []
    for candidate in viable:
        rec = candidate['details']
        name, credit = rec.get('title'), review._credit(rec)
        if (not name or not credit or (candidate['status'] != 'verified'
                and candidate.get('reasons') != ['recording_duration_unavailable']) or
                guest_key(name, credit) != source or _versions(rec) != _versions({'title': title})):
            return None
        releases.update(_named_releases(rec, album))
        if _GUEST_CREDIT.search(credit) and not _GUEST_TITLE.search(name):
            canonical.append((name, credit))
    verified = all(r['status'] == 'verified' for r in viable)
    if not canonical or (not releases and not verified):
        return None
    name, credit = min(canonical)
    return dict(title=name, artist=credit, ids=sorted(r['recording_id'] for r in viable),
                basis='fingerprint_and_named_release' if releases else 'fingerprint_and_duration',
                named_releases=sorted(releases))


def supported_labels(audit, title, artist, album):
    """Choose stable text after checking each plausible recording and the source label."""
    checked = _audio_candidates(audit)
    if checked is None or not checked[0]:
        return None
    viable, _ = checked
    if guest := _guest_labels(viable, title, artist, album):
        return guest
    titles, artists, releases, named_edits = set(), set(), set(), set()
    basis = 'fingerprint_and_duration'
    for row in viable:
        record = row['details']
        name, credit = record.get('title'), review._credit(record)
        if not all(isinstance(text, str) and text.strip() and len(text) <= 500 and
                   not any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in text) for text in (name, credit)):
            return None
        name, credit = name.strip(), credit.strip()
        name, credited_edit = _edit_labels(title, record, album)
        if not name or not _credit_agrees(artist, credit, record):
            return None
        name = name.strip()
        claimed = _TITLE_FEATURE.search(title) or _FEATURE.search(artist)
        documented = _TITLE_FEATURE.search(name) or _FEATURE.search(credit)
        if claimed and documented and _words(claimed[1]) != _words(documented[1]):
            return None
        same_title = same_song_label(_base_title(title), _base_title(name))
        named = _named_releases(record, album)
        if row['status'] != 'verified':
            # A missing provider duration supports only cosmetic/credit corrections
            # with matching title, related performer and positive parent membership.
            if not same_title or not named:
                return None
            basis = 'fingerprint_and_named_release'
        if credited_edit and row['status'] != 'verified':
            return None
        if not same_title and not credited_edit:
            if len(viable) != 1 or not named or _words(artist) != _words(credit):
                return None
        if credited_edit:
            named_edits.add(name)
        titles.add(name)
        artists.add(credit)
        releases.update(named)
    # A named edit can have both the old recording title and the catalog's
    # new title. Preserve the edit-specific wording when the supplied parent
    # explicitly identifies an edit and every other candidate names that song.
    if len(named_edits) == 1 and all(same_song_label(_base_title(other), _base_title(title))
                                     for other in titles - named_edits):
        titles = named_edits
    if (len(titles) > 1 and all(same_song_label(_base_title(title), _base_title(v)) for v in titles)
            and all(same_song_label(_base_title(a), _base_title(b)) for a in titles for b in titles)):
        titles = {title}  # the distinct catalog spellings agree on the song, not on a single replacement
    if len({_words(value) for value in titles}) != 1 or len({tag._normalize_label(v) for v in artists}) != 1:
        return None
    # If the only uncertainty is typography, leave that specific field alone.
    return {'title': next(iter(titles)) if len(titles) == 1 else title,
            'artist': next(iter(artists)) if len(artists) == 1 else artist,
            'ids': sorted(row['recording_id'] for row in viable),
            'basis': basis, 'named_releases': sorted(releases)}


def unspecified_parent(title, album):
    if not isinstance(title, str) or not title.strip():
        return False
    if album and re.search(r'\s*(?:\(single\)|[-–—]\s*single)\s*$', album, re.I):
        return False  # explicit single numbering already has a verified path
    return (_words(album or '') in ((), ('unknown',), ('unknown','album'), ('untitled',))
            or _words(_base_title(album or '')) == _words(_base_title(title)))


_single_searches = ContextVar('single_searches', default=None)


@contextmanager
def single_search_session():
    """Share successful release searches only across one preview and its recheck."""
    token = _single_searches.set({})
    try:
        yield
    finally:
        _single_searches.reset(token)


def official_filing(audit, title, artist, album, search=None):
    """Find an official single when the delivery leaves its parent unspecified.

    A separately named parent always wins. A multi-track single can provide one
    song and its actual position. The decision classifies this download without
    asserting which physical pressing supplied the audio.

    EMPTY_SINGLE_SEARCH distinguishes a completed search with no candidates
    from conflicting or incomplete evidence (None).
    """
    if not isinstance(title, str) or not title.strip() or not isinstance(artist, str) or not artist.strip():
        return None
    if not unspecified_parent(title, album):
        return None
    checked = _audio_candidates(audit)
    if checked is None:
        return None
    viable, duration = checked
    ids, nominated = set(), set()
    for candidate in viable:
        rec = candidate['details']
        if (not isinstance(rec.get('title'), str) or _words(rec['title']) != _words(_base_title(title))
                or not _credit_agrees(artist, review._credit(rec), rec)
                or _edit_labels(title, rec, album or '')[0] is None):
            return None
        ids.add(rec['id'])
        for release in rec.get('release-list') or ():
            if isinstance(release, dict) and _words(release.get('title') or '') == _words(_base_title(title)):
                if isinstance(release.get('id'), str):
                    nominated.add(release['id'])

    def eligible(release_id):
        try:
            metadata = lookup.get_release_metadata(release_id)
            if (metadata.get('release_id') != release_id or metadata.get('release_type') != 'Single'
                    or metadata.get('status') != 'Official'
                    or _words(metadata.get('album') or '') != _words(_base_title(title))
                    or not _credit_agrees(artist, metadata.get('album_artist') or '', {})):
                return None
            tracks = lookup.get_release_tracklist(release_id)
            if not tracks or not getattr(tracks, 'complete', False):
                return None
            positions = [(lookup._positive_integer(t.get('disc')), lookup._positive_integer(t.get('number'))) for t in tracks]
            if any(None in pos for pos in positions) or len(set(positions)) != len(tracks):
                return None
            counts = {d: sum(d == disc for disc, _ in positions) for d, _ in positions}
            if (set(counts) != set(range(1,len(counts)+1)) or
                    any({n for disc,n in positions if disc == d} != set(range(1, size+1))
                        for d,size in counts.items())):
                return None
            same = [(t,pos) for t,pos in zip(tracks, positions)
                    if _words(t.get('title') or '') == _words(_base_title(title))
                    and _edit_labels(title, {'title': t.get('title') or '',
                        'disambiguation': t.get('recording_disambiguation') or ''}, album or '')[0] is not None]
            if len(same) != 1:
                return None
            row, pos = same[0]
            length = lookup._positive_integer(row.get('recording_length') or row.get('length'))
            if length and abs(duration - length / 1000) > audio.MAX_DURATION_DIFFERENCE:
                return None
            # Catalog aliases and fingerprint misses need independent measured timing.
            if row.get('recording_id') not in ids and not length:
                return None
            return {'release_id': release_id, 'position': pos, 'tracks': list(tracks),
                    'album': metadata['album'], 'artist': metadata['album_artist'],
                    'disc_total': len(counts), 'track_totals': {str(d):v for d,v in counts.items()},
                    'linked': row.get('recording_id') in ids, 'country': metadata.get('country')}
        except (ValueError, OSError, RuntimeError, lookup.musicbrainzngs.MusicBrainzError):
            return None

    tried = sorted(nominated)[:5]
    found = [v for rid in tried if (v := eligible(rid))]
    if not found and search is not None:
        try:
            key = (artist, _base_title(title))
            searches = _single_searches.get() if not album else None
            extra = searches[key] if searches is not None and key in searches else search(*key)
        except (ValueError, OSError, RuntimeError, TypeError, KeyError, lookup.musicbrainzngs.MusicBrainzError) as error:
            if not album and lookup.provider_error_evidence('musicbrainz', error)['retryable']:
                raise
            return None
        if not isinstance(extra, (list, tuple)):
            return None
        if searches is not None and all(isinstance(rid, str) and rid for rid in extra):
            searches[key] = tuple(extra)
        if not album and not tried and not extra:
            return EMPTY_SINGLE_SEARCH
        found = [v for rid in extra[:5] if rid not in tried and (v := eligible(rid))]
    return min(found, key=lambda v: (not v['linked'], len(v['tracks']), v['country'] != 'US',
                                      v['release_id'])) if found else None


def corrections(track, proof, identity=None):
    if not proof:
        return []
    if identity is not None and (identity.get('verified') is not True or identity.get('user_approved')
                                 or identity.get('recording_id') not in proof['ids']):
        return []
    changes = []
    for field in ('title', 'artist'):
        previous = tuple(track.get(field) or ())
        value = proof[field]
        if len(previous) != 1 or previous[0] == value or identity is not None and identity.get(field) != value:
            continue
        changes.append({'path': Path(track['path']).resolve(), 'field': field, 'previous': previous[0],
                        'value': value, 'verified': True, 'source': SOURCE, 'basis': proof['basis'], 'recording_ids': proof['ids']})
    return changes


def track_corrections(track, audit, identity=None):
    values = [track.get(field) or () for field in ('title', 'artist', 'album')]
    if any(len(value) != 1 for value in values):
        return []
    proof = supported_labels(audit, *(value[0] for value in values))
    return corrections(track, proof, identity)
