"""Pair local album labels using corroborating song tags, before fingerprinting."""
from collections import defaultdict
from functools import lru_cache
from itertools import combinations
import re

from mixie_cue import name_key
import tag


SINGLE = re.compile(r'\s*(?:\(single\)|\[single\]|\s[-–—]\s*single)\s*$', re.I)
JOINT = re.compile(r'\s+(?:&|×|feat\.?|ft\.?|featuring)\s+', re.I)
VOLUME = re.compile(r'\bvol\.?\s+(?=(?:\d+|[ivxlcdm]+)\b)', re.I)
QUALIFIERS = frozenset('live remix remixes mix edit edition acoustic instrumental demo clean explicit '
                       'extended deluxe remaster remastered mono stereo reprise reissue version '
                       'karaoke bonus cover single volume disc disk'.split())


def _words(value):
    # Compare curly quotes and artist spellings like 3OH!3/3OH3 without
    # removing separating spaces or dropping version, guest or catalog words.
    value = tag._normalize_label(value).replace("'", '')
    return name_key(re.sub(r'(?<=\w)!(?=\w)', '', value))


@lru_cache(maxsize=8192)
def _label(key):
    artist, album = key
    credit = frozenset(_words(part) for name in JOINT.split(artist) for part in re.split(r'\s+and\s+', name, flags=re.I))
    bare = SINGLE.sub('', album)
    title = VOLUME.sub('volume ', bare)
    title = re.sub(r'\bdeluxe\s+edition\b', 'deluxe', title, flags=re.I)
    return credit, _words(title), bare != album


def song(metadata):
    """A missing, conflicting or non-single track tag cannot establish a single."""
    titles = {_words(SINGLE.sub('', value)) for value in metadata.get('title', ()) if value.strip()}
    if len(titles) != 1:
        return (), False
    title, = titles
    number, _ = tag.parse_track_number(metadata.get('track_number'))
    disc, _ = tag.parse_disc_number(metadata.get('disc_number'))
    totals = tag.get_track_totals(metadata) | tag.get_disc_totals(metadata)
    return title, max(int(number or 1), int(disc or 1), max(totals, default=1)) <= 1


def unfiled_single(album):
    """A loose song can have a provisional folder name but no supplied release."""
    tracks = album.get('tracks') or ()
    if len(tracks) != 1:
        return False
    row = tracks[0]
    unknown = {'', 'unknown', 'unknown album'}
    if not album.get('provisional_album') and tag._normalize_label(album.get('album') or '') not in unknown:
        return False
    if (any(tag._normalize_label(v) not in unknown for v in row.get('album') or ())
            or row.get('local_release_id') or row.get('catalog_number')):
        return False
    titles = row.get('title') or ()
    if len(titles) != 1 or tag._normalize_label(SINGLE.sub('', titles[0])) in (
            '', 'unknown', 'unknown title', 'unknown track'):
        return False
    # A named single can override inherited numbering. An inferred one cannot.
    for kind in ('track', 'disc'):
        if any(not re.fullmatch(r'0*1(?:\s*/\s*0*1)?', v.strip()) for v in row.get(kind + '_number') or ()):
            return False
        if any(not re.fullmatch(r'0*1', v.strip()) for v in row.get(kind + '_total') or ()):
            return False
    return True


def _one_typo(a, b):
    if len(a) != len(b):
        return False
    different = [(x, y) for x, y in zip(a, b) if x != y]
    if len(different) != 1:
        return False
    x, y = sorted(different[0], key=len)
    if (len(x) < 5 or not x.isalpha() or not y.isalpha() or len(y) - len(x) > 1
            or x in QUALIFIERS or y in QUALIFIERS or re.fullmatch('[ivxlcdm]+', x)
            or re.fullmatch('[ivxlcdm]+', y)):
        return False
    i = next((i for i, (p, q) in enumerate(zip(x, y)) if p != q), len(x))
    if len(x) != len(y):
        return x[i:] == y[i + 1:]
    return x[i + 1:] == y[i + 1:] or (x[i:i + 2] == y[i:i + 2][::-1] and x[i + 2:] == y[i + 2:])


def _eponymous(evidence, album):
    return bool(album) and evidence == {(album, True)}


def _same_artist_pair(left, right, songs):
    _, a, single_a = _label(left)
    _, b, single_b = _label(right)
    if not a or not b or (a != b and not _one_typo(a, b)):
        return False
    if a != b:
        # Venue, mix and catalog annotations can contain nearly identical words.
        # A typo in the main title never licenses a change to an edition label.
        def qualifiers(album):
            return [_words(text) for text in re.findall(r'\([^()]*\)|\[[^\[\]]*\]|\s[-–—]\s.*$', SINGLE.sub('', album))]
        if qualifiers(left[1]) != qualifiers(right[1]):
            return False
    first, second = songs(left), songs(right)
    if single_a or single_b or (len(first) == len(second) == 1):
        # The underlying song tag must independently agree across both labels.
        if any(_eponymous(first, title) and _eponymous(second, title) for title in (a, b)):
            return True
        if single_a or single_b:
            return False
    a_titles = {track for track, _ in first if track}
    b_titles = {track for track, _ in second if track}
    shared = len(a_titles & b_titles)
    # Shuffled tracks and repeated downloads count once per distinct song.
    return shared >= 2 and 3 * shared >= 2 * max(len(a_titles), len(b_titles))


def _cliques(keys, edges, ambiguous):
    """A spelling that fits two incompatible releases cannot join them by a chain."""
    seen = set()
    for first in sorted(keys):
        if first in seen:
            continue
        pending = [first]
        component = {first}
        while pending:
            adjacent = edges[pending.pop()] - component
            pending.extend(adjacent)
            component.update(adjacent)
        seen.update(component)
        if all(len(edges[key]) == len(component) - 1 for key in component):
            yield tuple(sorted(component))
        else:
            if ambiguous:
                ambiguous(sorted(component))
            yield from ((key,) for key in sorted(component))


def partitions(keys, evidence, *, ambiguous=None):
    """Map each exact (artist, album) label to its unambiguous local group."""
    keys = set(keys)
    songs = lru_cache(maxsize=None)(evidence)
    by_artist = defaultdict(list)
    for key in sorted(keys):
        credit, title, _ = _label(key)
        if title and () not in credit and credit != {('unknown', 'artist')}:
            by_artist[credit, len(title)].append(key)
    edges = defaultdict(set)
    for labels in by_artist.values():
        for a, b in combinations(labels, 2):
            if _same_artist_pair(a, b, songs):
                edges[a].add(b)
                edges[b].add(a)
    groups = list(_cliques(keys, edges, ambiguous))
    # Attach a solo credit to a joint credit only for the same eponymous
    # single and only when each has exactly one plausible counterpart.
    by_title = defaultdict(list)
    for group in groups:
        credit, album, _ = _label(group[0])
        if (album and () not in credit and credit not in ({('unknown', 'artist')}, {('various', 'artists')})
                and all(_label(key)[1] == album for key in group)):
            by_title[album].append((credit, group))
    partners = defaultdict(set)
    for album, candidates in by_title.items():
        for (a, first), (b, second) in combinations(candidates, 2):
            if not ((len(a) == 1 and a < b) or (len(b) == 1 and b < a)):
                continue
            joint = second if len(a) == 1 else first
            if not any(JOINT.search(key[0]) for key in joint):
                continue  # "and" in a band name alone cannot establish a guest.
            if all(_eponymous(songs(key), album) for key in (*first, *second)):
                partners[first].add(second)
                partners[second].add(first)
    result = {}
    for group in groups:
        chosen = group[0]
        if len(partners[group]) == 1:
            other, = partners[group]
            if len(partners[other]) == 1:
                chosen = min(chosen, other[0])
        elif len(partners[group]) > 1 and ambiguous:
            ambiguous([group[0], *(g[0] for g in sorted(partners[group]))])
        result.update((key, chosen) for key in group)
    return result


def label_preference(artist, album):
    credit, _, single = _label((artist, album))
    return -len(credit), single
