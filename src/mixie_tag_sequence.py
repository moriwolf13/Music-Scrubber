"""Map descriptive album tags to a complete named tracklist without assigning recording IDs."""
from pathlib import Path
from collections import Counter
import mixie_versions as variants
import re

import audio
import lookup
import mixie_album_defaults as defaults
import mixie_delivery_context as delivery
import mixie_recording_tags as labels
import review


def _song_key(title):
    title = re.sub(r'\s*[\[(]bonus track[\])]\s*$', '', title or '', flags=re.I)
    title = re.sub(r'\s*[\[(]with\s+[^()\[\]]+[\])]$', '', title, flags=re.I)
    base,marker = variants.master(title)
    words = tuple('you' if word=='u' else word for word in labels.name_key(labels._base_title(base)))
    # Word-spacing variants are discovery keys. Whole-album assignment must still be unique.
    compact = ''.join(words)
    return ((compact,) if len(compact)>=6 else words) + variants.master_key(marker)


def _credit_agrees(source, proposed, title, record):
    if labels._credit_agrees(source, proposed, record):
        return True
    guest = re.search(r'[\[(](?:with|feat\.?|ft\.?)\s+([^()\[\]]+)[\])]',title,re.I)
    parts = re.split(r'\s+(?:with|feat\.?|ft\.?)\s+', proposed,maxsplit=1,flags=re.I)
    return bool(guest and len(parts)==2 and labels.name_key(parts[0])==labels.name_key(source)
                and labels.name_key(parts[1])==labels.name_key(guest[1]))


def _album_key(title):
    return labels.name_key(re.sub(r'\s*[\[(](?:deluxe|expanded)(?: edition)?[\])]\s*$', '', title or '', flags=re.I))


def _candidates(audit, title, artist, *, inspected=None):
    """A competing song/credit or material version still belongs in Review."""
    checked = inspected if inspected is not None else labels._audio_candidates(audit)
    if checked is None:
        return None
    for item in checked[0]:
        rec = item['details']
        if not rec.get('title') or not (_song_key(rec['title']) == _song_key(title)
                    or labels.same_song_label(title, rec['title'])):
            return None
        if labels._versions(rec) != labels._versions({'title': title}):
            return None
        credit = review._credit(rec)
        if not credit or not _credit_agrees(artist, credit, title, rec):
            return None
    return checked


def _on_edition(candidates, title, artist, remote, duration):
    """Use the actual release slot to separate a recording from off-edition hits."""
    reference = {'title': remote.get('recording_title') or remote['title'],
                 'disambiguation': remote.get('recording_disambiguation') or ''}
    wanted = remote['recording_id']
    chosen = next((c for c in candidates if c['recording_id'] == wanted and c['status'] == 'verified'), None)
    if not chosen:
        return False
    rec = chosen['details']
    difference = chosen.get('duration_difference')
    # The ordinary three-second AcoustID window is much too wide for selecting edits.
    length = lookup._positive_integer(remote.get('length') or remote.get('recording_length'))
    if (not length or abs(round(duration * 1000) - length) > 50 or difference is None
            or round(abs(difference) * 1000) > 50 or _song_key(rec['title']) != _song_key(title)
            or not _credit_agrees(artist, review._credit(rec) or '', title, rec)
            or labels._versions(rec) != labels._versions(reference)):
        return False
    for other in candidates:
        if other['recording_id'] == wanted:
            continue
        details = other['details']
        delta = other.get('duration_difference')
        if delta is not None and round(abs(delta) * 1000) > 50:
            continue
        if (not details.get('title') or _song_key(details['title']) != _song_key(title)
                or not _credit_agrees(artist, review._credit(details) or '', title, details)
                or labels._versions(details) != labels._versions(rec)):
            return False
    return True


def closest(album, by_path, release_ids, *, confirmed_labels=None):
    rows = album['tracks']
    if not release_ids or len(rows) < 2:
        return {}, [], None
    lead = defaults.album_artist(rows)
    files = {}
    repeated = Counter(_song_key((row.get('title') or ('',))[0]) for row in rows)
    def slot_key(title, artist):
        base = _song_key(title)
        guests = labels.guest_key(variants.master(title)[0],artist)[2] if repeated[base]>1 else frozenset()
        return base,guests
    for row in rows:
        title, artist = row.get('title') or (), row.get('artist') or ()
        if len(title) != 1 or len(artist) != 1:
            return {}, [], None
        key = slot_key(title[0], artist[0])
        path = Path(row['path']).resolve()
        checked = labels._audio_candidates(by_path[path])
        if not key[0] or key in files or checked is None:
            return {}, [], None
        agrees = _candidates(by_path[path], title[0], artist[0], inspected=checked) is not None
        files[key] = (path, title[0], artist[0], checked, agrees)
    if not lead:
        return {}, [], None
    matches, dates = [], []
    supported_by_edition = []
    chosen, agreed = None, None
    # A bounded search can supply descriptive track order, never a pressing or an audio identity.
    for rid in list(dict.fromkeys(release_ids))[:12]:
        for _, meta, slots in delivery._references([rid]):
            if (len(slots) != len(rows) or not (delivery._album_matches(album['album'], meta)
                    or _album_key(meta['album']) and _album_key(meta['album']) == _album_key(album['album']))
                    or not labels._credit_agrees(lead, meta['album_artist'], {})):
                continue
            keys = {slot:slot_key(t['title'], review._credit(t) or t.get('artist') or meta['album_artist'])
                    for slot,t in slots.items()}
            if set(keys.values()) != files.keys():
                continue
            placement, supported, catalog = {}, {}, {}
            contextual = False
            anchors = 0
            for slot, remote in slots.items():
                path, title, artist, (candidates, duration), agrees = files[keys[slot]]
                accepted = lookup._accepted_recording(by_path[path], independent=True) or {}
                version = {'title': remote.get('recording_title') or remote['title'],
                           'disambiguation': remote.get('recording_disambiguation') or ''}
                printed_artist = review._credit(remote) or remote.get('artist') or artist
                if (_credit_agrees(artist, printed_artist, title, remote)
                        and labels._versions(version) == labels._versions({'title': title})):
                    catalog[path] = (slot, remote['recording_id'])
                if not agrees:
                    if not _on_edition(candidates, title, artist, remote, duration):
                        continue
                    contextual = True
                credit = review._credit(remote) or remote.get('artist') or artist
                acoustic = next((r['details'] for r in candidates if r['recording_id']==remote['recording_id']), {})
                if acoustic and credit == artist:
                    credit = review._credit(acoustic) or credit
                if not _credit_agrees(artist, credit, title, acoustic):
                    continue
                length = lookup._positive_integer(remote.get('length') or remote.get('recording_length'))
                if length and abs(duration - length/1000) > audio.MAX_DURATION_DIFFERENCE:
                    continue
                if (labels._versions({'title':title}) != labels._versions({'title':remote['title']})
                        or not labels._versions(version) <= labels._versions({'title':title})):
                    continue
                guest = re.search(r'[\[(](?:with|feat\.?|ft\.?)\s+([^()\[\]]+)[\])]',title,re.I)
                if guest and labels.name_key(credit)==labels.name_key(artist):
                    credits = [review._credit(r['details']) for r in candidates if r['status']=='verified'
                               and _credit_agrees(artist, review._credit(r['details']) or '', title,r['details'])]
                    credit = next((v for v in credits if labels.name_key(v)!=labels.name_key(artist)),credit)
                anchors += int(accepted.get('id') == remote['recording_id'])
                placement[path] = dict(slot=slot,title=remote['title'],artist=credit,
                                       printed_title=remote['title'], printed_credit_verified=True)
                equivalent_guest = labels.guest_key(title,artist)==labels.guest_key(remote['title'],credit)
                if (not agrees and (equivalent_guest or labels.same_song_label(title, remote['title'])
                        and labels.name_key(credit) == labels.name_key(artist))):
                    supported[path] = (slot, remote['recording_id'])
            anchored = anchors >= max(2, (len(files) + 1) // 2)
            if anchored and confirmed_labels is not None:
                supported_by_edition.append((catalog, supported))
            if len(placement) != len(files) or (contextual and not anchored):
                continue
            signature = {p:(v['slot'], _song_key(v['title']), labels.name_key(v['artist'])) for p,v in placement.items()}
            if agreed is not None and signature != agreed:
                return {}, [], None
            chosen, agreed = chosen or placement, signature
            matches.append(rid)
            dates.append({'date':(meta.get('original_release_date') or meta.get('date') or '',)})
    # A different track may still need listening. Spare the user a second question
    # only when the anchored editions agree on the exact slot and recording for this file.
    if supported_by_edition and confirmed_labels is not None:
        for _, precise in supported_by_edition:
            for path, evidence in precise.items():
                if all(catalog.get(path) == evidence for catalog, _ in supported_by_edition):
                    confirmed_labels.add(path)
    return chosen or {}, matches, defaults.prevalent(dates, 'date')
