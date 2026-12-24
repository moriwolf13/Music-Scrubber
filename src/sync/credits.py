"""Resolve printed credits for a player profile, independently of library tags."""
from __future__ import annotations

from pathlib import Path
import re
from typing import NamedTuple

from ingest.artist_folders import COMPILATION, checked_groups, feature_parts, group_settings, joint_names
from mixie_versions import credit_key, preferred_credit


class PlayerTags(NamedTuple):
    artist: str
    album_artist: str
    title: str


def lead_artists(library, requested):
    """Layer profile choices over the library's groups without changing either."""
    groups = {credit_key(name): name for name in group_settings(library)}
    names = [name.strip() for name in requested.split(';') if name.strip()]
    groups.update((credit_key(name), name) for name in checked_groups(names, {}))
    return groups


# Keep version qualifiers, including ones that come after an existing guest.
_TITLE_GUEST = re.compile(
    r'\s*[\[(]\s*(?:featuring|feat|ft)\.?\s+([^()\[\]]+?)[\])]|'
    r'\s+(?:featuring|feat|ft)\.?\s+([^()\[\]]+?)(?=\s+[\[(]|$)', re.I)


def _title_parts(title):
    guests = []

    def collect(match):
        guests.append((match[1] or match[2]).strip())
        return ''

    base = _TITLE_GUEST.sub(collect, title).strip()
    return base, guests


def _members(names, owners):
    """Keep a whole credited name intact unless we can identify a member."""
    for name in names:
        if credit_key(name) not in owners:
            parts = joint_names(name)
            if all(parts) and any(credit_key(p) in owners for p in parts):
                yield from parts
                continue
        yield name


def _guest_list(members, named, lead):
    guests = {}
    primary = credit_key(lead)
    seen = {credit_key(n) for n in members}
    for name in members:
        key = credit_key(name)
        if key and key != primary:
            guests.setdefault(key, name)
    # The title may repeat an existing credit using a different join phrase.
    for name in named:
        if credit_key(name) in seen:
            continue
        parts = joint_names(name)
        if any(credit_key(n) in seen for n in parts):
            for part in parts:
                if credit_key(part) not in seen:
                    guests.setdefault(credit_key(part), part)
        else:
            guests.setdefault(credit_key(name), name)
        seen.update(credit_key(n) for n in parts)
    values = list(guests.values())
    if len(values) < 2:
        return ''.join(values)
    return ', '.join(values[:-1]) + ' & ' + values[-1]


def player_tags(track, key, groups, *, multi_track=False):
    """Use saved groupings, explicit guests or an independent lead credit.

    The folder hint must match a whole performer. A standalone band name
    containing an ampersand or comma is not evidence of a guest.
    """
    if not track.artist or not track.title or track.multiple_titles or track.artist == COMPILATION:
        return None
    artist, featured = feature_parts(track.artist)
    album_artist, album_guests = feature_parts(track.credit)
    if not artist or not album_artist or artist == COMPILATION or (album_artist == COMPILATION and album_guests):
        return None
    performers = [artist, *track.extra_artists, *featured]
    album = [album_artist, *track.extra_credits, *album_guests]
    if (len(performers) == len(album) == 1 and artist == album_artist
            and len(joint_names(artist)) == 1 and credit_key(artist) not in groups):
        return None
    base, named = _title_parts(track.title)
    if not base:
        return None
    # If only the album mentions the guest, use it for a matching track.
    if len(performers) == 1 and credit_key(artist) in {
            credit_key(part) for name in album for part in [name, *joint_names(name)]}:
        performers = album

    path = Path(key).parts
    folder = path[0] if len(path) >= 3 else ''
    # Hints only select complete names. Saved choices also control spelling.
    hints = {credit_key(n) for n in (folder, album_artist, artist)
             if n and n != COMPILATION and len(joint_names(n)) == 1}
    hints.update(groups)
    # "A & B" plus "Song (feat. B)" is independent evidence for A.
    joint = joint_names(artist)
    named_keys = {credit_key(n) for n in named}
    remaining = [n for n in joint if credit_key(n) not in named_keys]
    from_title = remaining[0] if len(joint) > 1 and len(remaining) == 1 else ''
    if from_title:
        hints.add(credit_key(from_title))
    members = list(_members(performers, hints))
    names = {credit_key(n) for n in members}
    lead = next((groups[credit_key(n)] for n in members if credit_key(n) in groups), None)
    # A saved guest on one song must not split a multi-track album.
    if multi_track and credit_key(album_artist) in names:
        lead = groups.get(credit_key(album_artist), album_artist)
    if not lead:
        lead = next((n for n in (album_artist, folder, from_title, artist)
                     if n and credit_key(n) in names), artist)
    lead = preferred_credit(lead)

    if track.credit == COMPILATION:
        credit = COMPILATION
    elif credit_key(album_artist) in names or any(
            credit_key(n) == credit_key(lead) for n in _members(album, hints)):
        credit = lead
    else:
        credit = track.credit
    guests = _guest_list(members, named, lead)
    if not guests and credit_key(lead) not in groups:
        return None
    result = PlayerTags(lead, credit, f'{base} (feat. {guests})' if guests else track.title)
    if result == (track.artist, track.credit, track.title) and not (track.extra_artists or track.extra_credits):
        return None
    return result
