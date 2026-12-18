"""Track-level mastering and artist credits for the copies in one staged album."""
from collections import defaultdict
from pathlib import Path
import re
import unicodedata


_MASTER = re.compile(r'(?:(?:19|20)\d{2}\s+)?(?:digitally\s+)?remaster(?:ed)?'
                     r'(?:\s+(?:version|edition))?(?:\s+(?:19|20)\d{2})?', re.I)
_QUALIFIER = re.compile(r'\(([^()]*)\)|\[([^\[\]]*)\]|\s+[-–—]\s+([^()[\]]+)$')
_YEAR = re.compile(r'(?:19|20)\d{2}')
_PREFIX = re.compile(r'^\s*(?:\d{1,2}[-.])?\d{1,3}[\s._-]+')
_SUFFIX = re.compile(r'\s*\[[0-9a-f]{10}\]$', re.I)


def master(title):
    """Return the musical title and an explicit mastering label, preserving other qualifiers."""
    for match in reversed(list(_QUALIFIER.finditer(title))):
        value = next(part.strip() for part in match.groups() if part is not None)
        if _MASTER.fullmatch(value):
            return ' '.join((title[:match.start()] + ' ' + title[match.end():]).split()), value
    return title.strip(), ''


def master_key(label):
    if not label:
        return ()
    return ('remaster', *_YEAR.findall(label))


def effective_title(row):
    import mixie_recording_tags as labels
    values = row.get('title') or ()
    if len(values) != 1:
        return '', False
    title = values[0]
    base, marker = master(title)
    stem = _SUFFIX.sub('', Path(row.get('path') or '').stem)
    file_base, file_marker = master(_PREFIX.sub('', stem))
    if file_marker and labels.name_key(labels._base_title(base)) == labels.name_key(labels._base_title(file_base)):
        if marker and master_key(marker) != master_key(file_marker) and _YEAR.search(marker) and _YEAR.search(file_marker):
            return title, True
        if not marker:
            return f'{title} ({file_marker})', False
    return title, False


def paired_tracks(rows):
    """A unique marked and unmarked copy of the same song by the same performers."""
    import mixie_recording_tags as labels
    groups = defaultdict(list)
    for row in rows:
        title, conflict = effective_title(row)
        credit = ' & '.join(row.get('artist') or ())
        base, marker = master(title)
        if title and credit:
            groups[labels.guest_key(base, credit)].append((Path(row['path']).resolve(), title, marker, conflict))
    result = {}
    for members in groups.values():
        if len(members) == 2 and sum(bool(m[2]) for m in members) == 1 and not any(m[3] for m in members):
            result.update((path, title) for path, title, _, _ in members)
    return result


def same_paired_title(first, second):
    if first == second:
        return True
    if len(first) != len(second):
        return False
    changes = [(a,b) for a,b in zip(first,second) if a!=b]
    if len(changes)!=1:
        return False
    left,right = changes[0]
    if len(left)!=len(right) or len(left)<6:
        return False
    diff = [i for i,ch in enumerate(left) if ch!=right[i]]
    return (len(diff)==2 and diff[1]==diff[0]+1 and
            left[diff[0]:diff[1]+1]==right[diff[0]:diff[1]+1][::-1])


def supported_pair(audit, title, artist):
    """Keep the local mastering only when all plausible audio hits support the underlying song."""
    import mixie_recording_tags as labels
    import review
    evidence = labels._audio_candidates(audit)
    if not evidence or not evidence[0] or not any(c['status'] == 'verified' for c in evidence[0]):
        return False
    base, marker = master(title)
    local_song, lead, guests = labels.guest_key(base, artist)
    named_guests = set()
    for candidate in evidence[0]:
        rec = candidate['details']
        track, other_marker = master(rec.get('title') or '')
        song, performer, featured = labels.guest_key(track, review._credit(rec))
        if not song or not same_paired_title(song, local_song) or performer != lead or guests and featured != guests:
            return False
        if featured:
            named_guests.add(featured)
            if len(named_guests)>1:
                return False
        # A mastering label need not match the fingerprint service. Other material versions still matter.
        description = rec.get('disambiguation') or ''
        versions = labels._versions({'title':track, 'disambiguation':'' if _MASTER.fullmatch(description.strip()) else description})
        if versions != labels._versions({'title':base}):
            return False
        other_years = set(_YEAR.findall(other_marker + ' ' + description))
        if marker and _YEAR.search(marker) and other_years and not set(_YEAR.findall(marker)) & other_years:
            return False
    return True


# Exact artist aliases only. Accents on unrelated artists are significant.
_PREFERRED = {'various artists': 'Various Artists',
              'motley crue': 'Mötley Crüe', 'mötley crüe': 'Mötley Crüe'}


def preferred_credit(value):
    key = ' '.join(unicodedata.normalize('NFC', value or '').casefold().split())
    return _PREFERRED.get(key, value)


def compilation_credit(value):
    """Normalize the compilation placeholder without interpreting artist names."""
    if isinstance(value, str) and ' '.join(value.casefold().split()) == 'various artists':
        return 'Various Artists'
    return value


def release_artist(details):
    """Return the ID and both names of a single, unambiguous release artist."""
    entries = details.get('artist-credit')
    if not isinstance(entries, (list, tuple)) or len(entries) != 1:
        return None
    item = entries[0]
    if not isinstance(item, dict) or item.get('joinphrase'):
        return None
    artist = item.get('artist')
    if not isinstance(artist, dict):
        return None
    mbid, name = artist.get('id'), artist.get('name')
    credited = item.get('name') or name
    phrase = details.get('artist-credit-phrase') or credited
    if (not isinstance(mbid, str) or not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', mbid)
            or any(not isinstance(v, str) or not v.strip() or compilation_credit(v) == 'Various Artists'
                   for v in (name, credited))
            or not isinstance(phrase, str) or credit_key(phrase) != credit_key(credited)):
        return None
    return dict(id=mbid.lower(), name=name, credit=credited)


def compilation_changes(tags):
    """Only replace a whole credit. Never collapse a list of performers."""
    changes = {}
    for field in ('artist', 'album_artist'):
        values = tags.get(field) or ()
        if len(values) == 1:
            credit = compilation_credit(values[0])
            if credit != values[0]:
                changes[field] = credit
    return changes


def credit_key(value):
    return ' '.join(unicodedata.normalize('NFKC', preferred_credit(value) or '').translate(str.maketrans({'’':"'", '‘':"'", '–':'-', '‑':'-'})).casefold().split())


def canonical_spelling(credit, spellings):
    credit = preferred_credit(credit)
    if not credit or not spellings:
        return credit
    entire = spellings.get(credit_key(credit))
    if entire:
        return preferred_credit(entire)
    # Keep the printed join phrase, punctuation and any unverified guest name.
    parts = re.split(r'(\s+(?:feat\.?|ft\.?|featuring)\s+)',credit,flags=re.I)
    return ''.join((spellings.get(credit_key(part), part) if i%2==0 else part)
                   for i,part in enumerate(parts))


def official_credit(details, fallback=''):
    """Keep intentional credited aliases and join phrases. Repair case-only spelling on identified artists."""
    entries = details.get('artist-credit') or ()
    if not isinstance(entries, (list, tuple)):
        return fallback
    parts = []
    for entry in entries:
        if isinstance(entry, str):
            parts.append(entry)
            continue
        if not isinstance(entry, dict):
            return fallback
        artist = entry.get('artist') or {}
        if not isinstance(artist, dict):
            return fallback
        official = artist.get('name') or ''
        credited = entry.get('name') or official
        if not isinstance(credited, str) or not isinstance(entry.get('joinphrase', ''), str):
            return fallback
        if official and artist.get('id') and credit_key(credited) == credit_key(official):
            credited = official
        parts.append(credited + entry.get('joinphrase', ''))
    canonical = ''.join(parts).strip()
    return canonical if canonical and (not fallback or credit_key(canonical) == credit_key(fallback)) else fallback


def verified_spellings(audits):
    votes = defaultdict(set)
    for audit in audits:
        assessment = audit.get('assessment') if isinstance(audit, dict) else None
        if not isinstance(assessment, dict) or not assessment.get('complete') or assessment.get('errors'):
            continue
        for candidate in assessment.get('candidates') or ():
            if not isinstance(candidate, dict) or candidate.get('status') != 'verified':
                continue
            entries = (candidate.get('details') or {}).get('artist-credit') or ()
            for entry in entries if isinstance(entries, (list, tuple)) else ():
                artist = entry.get('artist') if isinstance(entry, dict) else None
                if isinstance(artist, dict) and artist.get('id') and isinstance(artist.get('name'), str):
                    name = artist['name']
                    if name.strip() and name.isprintable():
                        votes[credit_key(name)].add((artist['id'], name))
    return {key:next(iter(identities))[1] for key, identities in votes.items() if len(identities) == 1}


def same_master_slot(title, artist, remote):
    import mixie_recording_tags as labels
    import review
    base, marker = master(title)
    other, other_marker = master(remote.get('title') or '')
    if bool(marker) != bool(other_marker):
        return False
    if marker and _YEAR.search(marker) and _YEAR.search(other_marker) and master_key(marker)!=master_key(other_marker):
        return False
    first, lead, guest = labels.guest_key(base, artist)
    second, other_lead, other_guest = labels.guest_key(other, review._credit(remote) or remote.get('artist') or artist)
    return bool(first and same_paired_title(first, second) and lead==other_lead and (not guest or guest==other_guest))
