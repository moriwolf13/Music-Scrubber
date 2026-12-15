"""Descriptive defaults for an owned album. Count each file once per value."""
from collections import Counter
import re

import tag
from mixie_versions import compilation_credit


def _votes(rows, field):
    votes, spelling = Counter(), {}
    for row in rows:
        seen = set()
        for raw in row.get(field) or ():
            if not isinstance(raw, str) or not raw.strip():
                continue
            value = raw.strip()
            if field == 'genre' and tag.is_uncertain_genre(value):
                continue
            if field == 'date':
                try:
                    value = tag.validate_manual_metadata({'date': value})['date']
                except ValueError:
                    continue
            if field == 'artist':
                value = re.split(r'\s+(?:feat\.?|ft\.?|featuring)\s+', value, maxsplit=1, flags=re.I)[0].strip()
            if field in ('artist', 'album_artist'):
                value = compilation_credit(value)
            key = tag._normalize_label(value)
            if key:
                spelling.setdefault(key, value)
                seen.add(key)
        votes.update(seen)
    return votes, spelling


def prevalent(rows, field):
    votes, spelling = _votes(rows, field)
    if not votes:
        return None
    top = max(votes.values())
    leaders = [k for k, count in votes.items() if count == top]
    if len(leaders) == 1:
        return spelling[leaders[0]]
    if field == 'date':
        years = {spelling[k][:4] for k in leaders}
        if len(years) == 1:
            return years.pop()
    if field == 'genre':
        # Equal popularity has no musical implications. Choose consistently even on a shuffled drop.
        return spelling[min(leaders)]
    return None


def album_artist(rows):
    explicit, spelling = _votes(rows, 'album_artist')
    if len(explicit) == 1:
        return next(iter(spelling.values()))
    votes, leads = _votes(rows, 'artist')
    if votes:
        winner, count = votes.most_common(1)[0]
        if count * 2 > len(rows) and (len(explicit)<2 or explicit[winner]*2>sum(explicit.values())):
            return leads[winner]
    if not explicit and len(votes) >= 3:
        return 'Various Artists'
    return None
