"""Compare catalog labels without losing song versions or edition numbers.

These comparisons never identify audio. Ingest first requires a one-to-one
recording assignment. Review uses the same rules on complete tracklists.
"""
import re

import mixie_edition_labels as versions
import mixie_recording_tags as labels

# Some catalog lengths are printed to the nearest second. This tolerance
# applies to edition comparisons only, never to duplicate detection.
ROUNDING_MS = 1000
VOLUMES = dict(one='1', two='2', three='3', four='4', five='5', six='6',
               seven='7', eight='8', nine='9', ten='10')
RATINGS = frozenset({'clean', 'explicit'})
EDITION_WORDS = frozenset({
    'bonus', 'deluxe', 'expanded', 'special', 'standard', 'anniversary', 'mono',
    'stereo', 'volume', 'disc', 'part', 'instrumental', 'original', 'acoustic',
    'uncensored', 'censored', 'alternate', 'extended', 'single', 'studio', 'radio',
})


def words(text):
    """Ignore typography in comparison keys only. Keep numbers and word order."""
    if not isinstance(text, str):
        return ()
    plain = re.sub(r"(?<=\w)['’ʼ](?=\w)", '', text)
    return labels.name_key(plain.replace(' + ', ' & '))


def album_key(title):
    """Allow a volume label and 'Greatest Hits' to move, retaining their meaning."""
    tokens = list(words(title))
    volume = None
    for i, word in enumerate(tokens[:-1]):
        if word in ('vol', 'volume'):
            number = VOLUMES.get(tokens[i + 1], tokens[i + 1])
            if number.isdigit():
                volume = number
                del tokens[i:i+2]
                break
    if tokens[-2:] == ['greatest', 'hits']:
        tokens = tokens[-2:] + tokens[:-2]
    return tuple(tokens), volume


def _typo(left, right):
    """One insertion, deletion, substitution or adjacent swap in a long word."""
    for word in (left, right):
        if (len(word) < 6 or not word.isalpha() or word in EDITION_WORDS
                or word in VOLUMES or labels._VERSION.fullmatch(word)
                or re.fullmatch('[ivxlcdm]+', word)):
            return False
    if len(left) > len(right):
        left, right = right, left
    if len(right) - len(left) > 1:
        return False
    i = next((i for i, pair in enumerate(zip(left, right)) if pair[0] != pair[1]), len(left))
    if len(left) < len(right):
        return left[i:] == right[i+1:]
    return left[i+1:] == right[i+1:] or (
        left[i:i+2] == right[i:i+2][::-1] and left[i+2:] == right[i+2:])


def close_words(a, b):
    if not a or len(a) != len(b):
        return False
    differences = [(x, y) for x, y in zip(a, b) if x != y]
    return not differences or (len(differences) == 1 and _typo(*differences[0]))


def same_album(a, b):
    return a[1] == b[1] and close_words(a[0], b[0])


def printed_key(printed, recording):
    """Compare each print directly to the recording, never to a chain of near matches."""
    a, b = words(printed), words(recording)
    return b if close_words(a, b) else a or (printed.strip(),)


def credit_key(printed, recording):
    """Only the exact recording can supply a guest omitted from a printed credit."""
    guest = labels._FEATURE.search(recording)
    if guest:
        lead = labels.name_key(recording[:guest.start()])
        shown = labels._FEATURE.search(printed)
        if (lead and labels.name_key(printed) == lead) or (
                shown and labels.name_key(printed[:shown.start()]) == lead
                and labels.name_key(shown[1]) == labels.name_key(guest[1])):
            printed = recording
    return labels.name_key(printed)


def version_key(record):
    """Keep version qualifiers, including the year of a particular remaster."""
    flags = versions._rendition(record)
    descriptions = versions._version_descriptions(record)
    for part in versions._version_parts(record):
        if re.search(r'\b(?:edit|censored|uncensored)\b', part, re.I):
            flags.add('edit')
            descriptions.setdefault('edit', set()).add(words(part))
    return frozenset(flags), frozenset((name, frozenset(text)) for name, text in descriptions.items())


def edition_key(meta, ratings=()):
    """A blank label can inherit one rating, never decide between two ratings."""
    album = dict(meta, title=meta.get('album') or meta.get('title') or '')
    flags, descriptions = version_key(album)
    if len(ratings) == 1 and not flags & RATINGS:
        flags = flags.union(ratings)
    # Regional release dates and catalog numbers are interchangeable here.
    # A matching track count alone can't establish a deluxe or expanded edition.
    variants = frozenset(words(meta.get('disambiguation'))) & {'deluxe', 'expanded', 'anniversary'}
    return flags, descriptions, variants
