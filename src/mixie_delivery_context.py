"""Cross-check the delivered sequence against the printed tracks of named official releases."""
from collections import Counter
from pathlib import Path
import re

import audio
import lookup
import mixie_edition_labels as edition
import mixie_recording_tags as labels
import review
import tag

TIGHT_SECONDS = 0.05


def _album_matches(source, meta):
    name = meta.get('album') or ''
    exact = labels.name_key(source)
    if exact and exact in (labels.name_key(name), labels.name_key(name + ' ' + (meta.get('disambiguation') or ''))):
        return True
    # In typographic album titles a vertical stroke may be printed as I or |.
    # Preserve every other character, including brackets, degrees and underscores.
    def symbolic(value):
        if not value or any(c.isalnum() and c not in 'I' for c in value):
            return None
        return value.replace('I', '|') if any(c not in ' I|' for c in value) else None
    return symbolic(source) is not None and symbolic(source) == symbolic(name)


def audio_discs(tracks):
    """Use the complete CD sequence from a CD plus concert video package.

    Leave all-audio sets intact. Never infer video from the track titles, or
    drop an unidentified medium, a bonus CD or a DVD-Audio disc.
    """
    video = {'dvd-video', 'blu-ray', 'hd-dvd', 'vhs'}
    formats = {}
    for track in tracks:
        medium = (track.get('medium_format') or '').casefold()
        disc = lookup._positive_integer(track.get('disc'))
        if not disc or formats.setdefault(disc, medium) != medium:
            return []
    kinds = set(formats.values())
    if not kinds & video:
        return tracks
    if (kinds - video != {'cd'} or set(formats) != set(range(1, len(formats) + 1))):
        return []
    discs = sorted(d for d in formats if formats[d] == 'cd')
    numbers = {disc: index for index, disc in enumerate(discs, 1)}
    audio = lookup.ReleaseTracklist()
    audio.complete = getattr(tracks, 'complete', False)
    for track in tracks:
        disc = int(track['disc'])
        if disc in numbers:
            audio.append(dict(track, disc=numbers[disc]))
    return audio


def _references(identifiers, *, limit=edition.MAX_EDITIONS, expected_size=None, audio_only=False):
    if not identifiers or len(set(identifiers)) > limit:
        return
    for rid in sorted(set(identifiers)):
        try:
            tracks = None
            if expected_size is not None:
                tracks = lookup.get_release_tracklist(rid)
                if not getattr(tracks, 'complete', False):
                    continue
                if audio_only:
                    tracks = audio_discs(tracks)
                if len(tracks) != expected_size:
                    continue
            meta = lookup.get_release_metadata(rid)
            if (meta.get('release_id') != rid or meta.get('status') != 'Official'
                    or not edition._label(meta.get('album')) or not edition._label(meta.get('album_artist'))):
                continue
            if tracks is None:
                tracks = lookup.get_release_tracklist(rid)
        except (OSError, ValueError, lookup.musicbrainzngs.MusicBrainzError):
            continue
        if not getattr(tracks, 'complete', False) or not tracks:
            continue
        slots = {}
        for t in tracks:
            slot = tuple(lookup._positive_integer(t.get(k)) for k in ('disc', 'number'))
            if None in slot or slot in slots or not edition._label(t.get('title')) or not t.get('recording_id'):
                break
            slots[slot] = t
        else:
            discs = {d for d, _ in slots}
            if discs == set(range(1, len(discs) + 1)) and all(
                sorted(n for d, n in slots if d == disc) == list(range(1, 1+sum(d == disc for d, _ in slots)))
                for disc in discs):
                yield rid, meta, slots


def _audio(audit, *, cue=False):
    ev = audit.get('evidence') or {}
    errors = ev.get('errors') or []
    budget_only = cue and errors and all(isinstance(e, dict) and e.get('code') == 'candidate_budget_exhausted' for e in errors)
    if not (ev.get('complete') is True and not errors or budget_only):
        return None
    try:
        fp = audio._validated_fingerprint(ev['fingerprint'])
        scores, failures = audio._parse_candidates(ev['matches'])
    except (KeyError, ValueError, TypeError):
        return None
    records = ev.get('recordings')
    if failures or scores != ev.get('candidates') or not isinstance(records, dict):
        return None
    checked = audio.assess_recording_candidates(fp, scores, records, complete=not errors, errors=errors)
    anchor = lookup._accepted_recording(audit, independent=True) or {}
    if anchor and (checked['status'] != 'verified' or (checked.get('details') or {}).get('id') != anchor['id']):
        return None
    return fp['duration'], checked['candidates'], anchor.get('id')


def _source_title(title, reference, slot):
    if labels.same_song_label(title, reference) or labels.same_song_label(labels._base_title(title), reference):
        return True
    # Some download tags repeat the printed ordinal as a text prefix.
    prefix = re.fullmatch(r'(\d{1,3})[.]\s*(.+)', title, re.S)
    return bool(prefix and int(prefix[1]) == slot[1] and labels.same_song_label(prefix[2], reference))


def _compatible_contender(artist, printed, record, contender, direct):
    """An equally timed alternative must agree on the performance and performer."""
    if not labels._credit_agrees(artist, review._credit(contender), contender):
        return False
    material = edition._rendition(contender) - {'explicit', 'clean'}
    reference = {'title': printed}
    if (material - (edition._rendition(record) | edition._rendition(reference))
            or edition._conflicting_version(contender, record) or edition._conflicting_version(contender, reference)):
        return False
    if (labels.same_song_label(printed, contender['title'])
            or labels.same_song_label(record.get('title'), contender['title'])):
        return True

    # A long credited title can vary by a repeated letter in one word.
    left, right = labels.name_key(printed), labels.name_key(contender['title'])
    changed = [(a, b) for a, b in zip(left, right) if a != b]
    if len(left) == len(right) and len(left) >= 6 and len(changed) == 1:
        a, b = changed[0]
        if re.sub(r'(.)\1+', r'\1', a) == re.sub(r'(.)\1+', r'\1', b):
            return True
    works = edition._work_ids(record) if direct else set()
    return len(works) == 1 and works == edition._work_ids(contender)


def _track_label(row, data, track, slot, cue, heard, shared_recordings=()):
    path = Path(row['path']).resolve()
    title = cue['title'] if cue else (row.get('title') or ('',))[0]
    artist = cue['artist'] if cue else (row.get('artist') or ('',))[0]
    printed = track['title']
    if not title or not artist:
        return None
    duration, candidates, anchor = data
    length = lookup._positive_integer(track.get('length'))
    if not length:
        return None
    delta = abs(duration - length/1000)
    rid = track['recording_id']
    by_id = {r['recording_id']:r for r in candidates}
    chosen = by_id.get(rid) or {}
    record = chosen.get('details') or {}
    direct = chosen.get('status') == 'verified' and labels._credit_agrees(artist, review._credit(record), record)
    supplied_title = _source_title(title, printed, slot)
    if not supplied_title:
        language = re.fullmatch(r'(.+?) \(([A-Za-z]+ version)\)', printed, re.I)
        if not (cue and direct and language and delta <= TIGHT_SECONDS
                and labels.same_song_label(title, language[1]) and labels.same_song_label(title, record.get('title'))
                and labels.name_key(record.get('disambiguation')) == labels.name_key(language[2])
                and all(not re.search(r'\bversion\b', (c.get('details') or {}).get('disambiguation') or '', re.I)
                        or labels.name_key(c['details']['disambiguation']) == labels.name_key(language[2])
                        for c in candidates if c.get('status') == 'verified')):
            return None
    supplied_number, _ = tag.parse_track_number(row.get('track_number') or ())
    supplied_disc, _ = tag.parse_disc_number(row.get('disc_number') or ())
    coarse = (rid in shared_recordings and str(supplied_number) == str(slot[1])
              and str(supplied_disc or 1) == str(slot[0]) and delta > TIGHT_SECONDS and length % 1000 == 0 and delta < 1
              and record and chosen.get('reasons') == ['duration_conflict']
              and labels._credit_agrees(artist, review._credit(record), record)
              and labels.same_song_label(title, printed) and labels.name_key(printed) != labels.name_key(record['title']))
    if delta > TIGHT_SECONDS and not coarse:
        return None
    plausible = [r for r in candidates if r.get('status') in ('verified','probable') and isinstance(r.get('details'),dict)
                 and not {'duration_conflict','low_confidence','invalid_score'}.intersection(r.get('reasons', ()))]
    if path not in heard:
        if anchor and anchor != rid:
            alternate = by_id.get(anchor) or {}
            supported = alternate.get('details') or {}
            if not (cue and alternate.get('status') == 'verified' and delta <= TIGHT_SECONDS
                    and labels.same_song_label(printed, supported.get('title'))
                    and labels._credit_agrees(artist, review._credit(supported), supported)
                    and edition._rendition(supported) == edition._rendition({'title': printed})
                    and not edition._conflicting_version(supported, {'title': printed})):
                return None
            direct = False
        if not direct and not coarse:
            if not cue or plausible and not any(labels.same_song_label(printed,r['details'].get('title'))
                and labels._credit_agrees(artist,review._credit(r['details']),r['details'])
                and not edition._rendition(r['details']) for r in plausible):
                return None
        for other in plausible:
            difference = other.get('duration_difference')
            # A compilation hit with no catalog duration does not tie an on-edition
            # recording whose printed timing and complete delivered sequence agree.
            tied = difference <= TIGHT_SECONDS if difference is not None else not direct
            if (other['recording_id'] != rid and tied
                    and not _compatible_contender(artist, printed, record, other['details'], direct)):
                return None
    # The on-release recording may be shared by differently credited bonus cuts.
    # Without direct support preserve exactly the supplied song, including version.
    output, credit = title, artist
    sourced = []
    if direct and path not in heard:
        if not edition._label(record.get('title')) or not edition._label(review._credit(record)):
            return None
        claimed = edition._rendition({'title': printed}) - {'explicit','clean'}
        actual = edition._rendition(record) - {'explicit','clean'}
        if actual - claimed or edition._conflicting_version({'title':printed}, record):
            return None
        output = title if claimed - actual else record['title']
        # A delivery qualifying a mix or a track-specific guest retains its printed edition credit.
        if labels._TITLE_FEATURE.search(title) or labels._TITLE_FEATURE.search(printed):
            output = printed
        if cue:
            output = cue['title']
        credit, sourced = review._credit(record), [rid]
    return {'title':output,'artist':credit,'ids':sourced,'slot':slot,'printed_title':printed,
            'basis':'whole_delivery_tracklist','anchor':bool(anchor and anchor == rid and path not in heard),
            'precise':delta <= TIGHT_SECONDS,'direct':bool(sourced)}


def _printed_edit_track(row, data, slots):
    """Match a precisely timed recording on the explicitly named edition."""
    duration, candidates, anchor = data
    local = {'title': (row.get('title') or ('',))[0]}
    artist = (row.get('artist') or ('',))[0]
    verified = {c['recording_id']: c['details'] for c in candidates if c.get('status') == 'verified'}
    plausible = [c for c in candidates if c.get('status') in ('verified', 'probable')
                 and not {'low_confidence','duration_conflict'}.intersection(c.get('reasons') or ())]
    edit_pair = bool(not anchor and len(plausible) == len(verified) and
                     lookup.clean_explicit_catalog_equivalent(list(verified.values())))
    if edit_pair:
        lengths = [lookup._positive_integer(rec.get('length')) for rec in verified.values()]
        edit_pair = all(lengths) and max(lengths) - min(lengths) <= 50
    options = []
    for slot, track in slots.items():
        rid = track['recording_id']
        rec = verified.get(rid)
        length = lookup._positive_integer(track.get('length') or track.get('recording_length'))
        if (not rec or not length or abs(duration - length/1000) > TIGHT_SECONDS or anchor and anchor != rid
                or not labels._credit_agrees(artist, review._credit(rec), rec)):
            continue
        printed = {'title': track['title']}
        if (edition._rendition(local) - (edition._rendition(printed) | edition._rendition(rec))
                or edition._conflicting_version(local, printed)):
            continue
        # The named album may print a short title for a recording with a long
        # edit name. The independent ID + measured slot identifies the track.
        if any(c.get('recording_id') != rid and c.get('status') == 'verified'
               and c.get('duration_difference') is not None and c['duration_difference'] <= TIGHT_SECONDS
               and (edition._rendition(c['details']) - {'explicit','clean'} - edition._rendition(rec)
                    or edition._conflicting_version(c['details'], rec)) for c in candidates):
            continue
        # The printed slot can corroborate a song shared by clean/explicit IDs.
        # Even if the recording-level clocks differ from the file, this specific
        # edition's printed clock must match within 50 ms. Claim only its tags.
        shared_song = edit_pair and _source_title(local['title'], track['title'], slot)
        if edit_pair and not shared_song:
            continue
        options.append({'title':track['title'], 'printed_title':track['title'], 'slot':slot,
                        'artist':review._credit(track) or review._credit(rec), 'ids':[] if shared_song else [rid],
                        'anchor':anchor == rid, 'shared_song':shared_song, 'precise':True, 'direct':True,
                        'printed_credit_verified':True, 'basis':'recording_on_named_edition'})
    return options[0] if len(options) == 1 else None


def complete_album(album, audits, ids, cues, heard):
    rows = album['tracks']
    if len(rows) < 3 or not ids:
        return {}, []
    inputs = []
    for row in rows:
        path = Path(row['path']).resolve()
        data = _audio(audits[path], cue=bool(cues))
        if not data:
            return {}, []
        inputs.append((row,path,data))
    if len({round(data[0], 1) for _, _, data in inputs}) < 3:
        return {}, []
    independent = sum(bool(data[2]) and p not in heard for _,p,data in inputs)
    if not independent:
        return {}, []
    answers = []
    for rid,meta,slots in _references(ids):
        if (meta.get('release_type') not in ('Album','EP') or not _album_matches(album['album'],meta)
                or len(slots) != len(rows)):
            continue
        qualifier = meta.get('disambiguation') or ''
        explicit_edit = (not cues and not heard and re.search(r'\b(?:19|20)\d{2}\b', qualifier)
                         and re.search(r'\b(?:edit|mix|version|remaster(?:ed)?)\b', qualifier, re.I)
                         and labels.name_key(album['album']) == labels.name_key(meta['album'] + ' ' + qualifier))
        if explicit_edit:
            mapped = {p: _printed_edit_track(row, data, slots) for row, p, data in inputs}
            if (all(mapped.values()) and len({v['slot'] for v in mapped.values()}) == len(slots)
                    and any(v['anchor'] for v in mapped.values())
                    and sum(v['anchor'] or v['shared_song'] for v in mapped.values()) >= 2
                    and all(labels._credit_agrees((r.get('album_artist') or r.get('artist') or ('',))[0],
                                                  meta['album_artist'], {}) for r, _, _ in inputs)):
                answers.append((rid, mapped))
                continue
        if independent < 2:
            continue
        counts = Counter(t['recording_id'] for t in slots.values())
        shared_recordings = {key for key, count in counts.items() if count > 1}
        mapping, used = {}, set()
        for row,path,data in inputs:
            cue = cues.get(path)
            artist = cue['artist'] if cue else (row.get('artist') or ('',))[0]
            if not artist or not labels._credit_agrees(artist,meta.get('album_artist') or '',{}):
                break
            possible = [(s,t) for s,t in slots.items() if not cue or s == (cue['disc'],cue['number'])]
            options = [item for s,t in possible if (item := _track_label(row,data,t,s,cue,heard,shared_recordings))]
            if len(options) != 1 or options[0]['slot'] in used:
                break
            mapped = options[0]
            used.add(mapped['slot'])
            mapping[path] = mapped
        else:
            n = len(rows)
            if (sum(v['anchor'] for v in mapping.values()) >= 2
                    and sum(v['direct'] for v in mapping.values()) >= max(2,(n*4+4)//5)
                    and sum(v['precise'] for v in mapping.values()) >= n-(1 if n >= 8 else 0)):
                answers.append((rid,mapping))
    if not answers:
        return {}, []
    def tags(mapping):
        return {p:(v['title'],v['artist'],v['slot']) for p,v in mapping.items()}
    base = answers[0][1]
    if any(tags(m) != tags(base) for _,m in answers[1:]):
        return {}, []
    return base,[rid for rid,_ in answers]


def _single_album_artist(source, record, release):
    canonical = review._credit(record)
    if labels._credit_agrees(source, release.get('artist-credit-phrase') or '', record):
        return canonical
    # MusicBrainz may credit a band and its performers in parentheses on the single.
    # Confirm both credited entities, their join phrase, and the first artist's catalog ID.
    credits = release.get('artist-credit') or []
    performers = record.get('artist-credit') or []
    guest = labels._FEATURE.search(source)
    if (not guest or len(credits) != 4 or credits[1] != ' (' or credits[3] != ')'
            or len(performers) != 1 or not all(isinstance(item,dict) for item in (performers[0],credits[0],credits[2]))):
        return None
    lead = credits[0].get('artist') or {}
    second = credits[2].get('artist') or {}
    if (lead.get('id') and lead['id'] == (performers[0].get('artist') or {}).get('id')
            and labels.name_key(guest[1]) == labels.name_key(second.get('name'))):
        return canonical
    return None


def identified_parent(album, audit, identifiers):
    """Repair a mislabeled file when its only verified recording has a unique slot on the named parent."""
    row, = album['tracks']
    checked = labels._audio_candidates(audit)
    accepted = lookup._accepted_recording(audit, independent=True) or {}
    if not checked or len(checked[0]) != 1 or not accepted:
        return None
    (candidate,), duration = checked
    recording = candidate['details']
    credit = review._credit(recording)
    if (candidate.get('status') != 'verified' or candidate['recording_id'] != accepted.get('id')
            or candidate.get('score', 0) < 0.99 or not edition._label(credit)):
        return None
    members = {r['id'] for r in recording.get('release-list', ()) if r.get('id')
               and _album_matches(album['album'], {'album':r.get('title'), 'disambiguation':r.get('disambiguation')})}
    if not members or not members <= set(identifiers) or len(members) > edition.MAX_EDITIONS:
        return None
    answers = []
    for rid, meta, slots in _references(members):
        if not _album_matches(album['album'], meta) or meta.get('release_type') not in ('Album','EP'):
            return None
        hits = [(pos,t) for pos,t in slots.items() if t['recording_id'] == candidate['recording_id']]
        if len(hits) != 1:
            return None
        pos, t = hits[0]
        length = lookup._positive_integer(t.get('length') or t.get('recording_length'))
        tolerance = 0.5 if length and length % 1000 == 0 else TIGHT_SECONDS
        if (not length or abs(length/1000 - duration) > tolerance
                or not labels.same_song_label(t['title'], recording.get('title'))
                or not labels._credit_agrees(credit, meta['album_artist'], recording)
                or edition._rendition({'title': (row.get('title') or ('',))[0]})
                    - (edition._rendition(t) | edition._rendition(recording))):
            return None
        sizes = Counter(d for d,n in slots)
        proof = {'title':t['title'], 'artist':review._credit(t) or credit, 'ids':[recording['id']],
                 'basis':'recording_on_named_edition', 'named_releases':sorted(members)}
        filing = {'parent':True, 'position':pos, 'tracks':list(slots.values()), 'album':meta['album'],
                  'artist':meta['album_artist'], 'date':meta.get('original_release_date') or meta.get('date'),
                  'disc_total':len(sizes), 'track_totals':{str(d): n for d,n in sizes.items()}, 'release_id':rid}
        answers.append((proof, filing, rid))
    if len(answers) != len(members):
        return None
    signatures = {(proof['title'], proof['artist'], f['position'], f['album'], f['artist'],
                   tuple(sorted(f['track_totals'].items()))) for proof,f,_ in answers}
    if len(signatures) != 1:
        return None
    if len({f['date'] for _,f,_ in answers}) > 1:
        answers[0][1]['date'] = None
    return answers[0]


def purchased_track(album, audit, identifiers):
    """Select one high-confidence recording on the explicitly supplied parent or its official single."""
    row, = album['tracks']
    title, artist = ((row.get(k) or ('',))[0] for k in ('title','artist'))
    if not title or not artist or not identifiers or len(row.get('artist') or ()) != 1 or len(row.get('title') or ()) != 1:
        return None
    checked = labels._audio_candidates(audit)
    if not checked or len(checked[0]) < 2 or not all(c['status'] == 'verified' for c in checked[0]):
        return None
    candidates, duration = checked
    eponymous = labels.name_key(title) == labels.name_key(album['album'])
    counts = tag.get_track_totals(row)
    number = tag.parse_track_number(row.get('track_number') or ())[0]
    disc = tag.parse_disc_number(row.get('disc_number') or ())[0] or 1
    if not eponymous and (len(counts) != 1 or not number or int(number) < 1):
        return None
    result = []
    for rid,meta,slots in _references(identifiers):
        if not _album_matches(album['album'],meta):
            continue
        if eponymous:
            if meta.get('release_type') != 'Single' or set(slots) != {(1,1)}:
                continue
            slot = (1,1)
        else:
            if (meta.get('release_type') not in ('Album','EP') or len(slots) not in counts
                    or any(d != 1 for d,_ in slots)):
                continue
            slot = (disc,int(number))
        remote = slots.get(slot)
        if not remote or not labels.same_song_label(title,remote['title']):
            continue
        hits = [c for c in candidates if c['recording_id'] == remote['recording_id']]
        if len(hits) != 1:
            continue
        chosen = hits[0]['details']
        parent = next((r for r in chosen.get('release-list', ()) if r.get('id') == rid), {})
        filing_artist = _single_album_artist(artist, chosen, parent) if eponymous else meta.get('album_artist')
        if not (parent and filing_artist and labels._credit_agrees(artist,review._credit(chosen),chosen)
                and labels._credit_agrees(artist,filing_artist,chosen)
                and labels.same_song_label(title,chosen.get('title'))
                and edition._rendition({'title':title}) == edition._rendition(chosen)):
            continue
        length = lookup._positive_integer(remote.get('length') or remote.get('recording_length'))
        if not length or abs(duration-length/1000) > (audio.MAX_DURATION_DIFFERENCE if eponymous else TIGHT_SECONDS):
            continue
        # Every competing cover must belong to another artist and parent. A competing
        # rendition from the same performer needs both exact timing and a different parent.
        selected = True
        for c in candidates:
            if c is hits[0]:
                continue
            rec = c['details']
            if c['recording_id'] in {t['recording_id'] for t in slots.values()}:
                selected = False
            if labels._credit_agrees(artist,review._credit(rec),rec) and (
                    not edition._rendition(rec) or c['duration_difference'] <= TIGHT_SECONDS
                    or abs(duration-length/1000) > TIGHT_SECONDS):
                selected = False
        if not selected:
            continue
        proof = {'title':chosen['title'],'artist':review._credit(chosen),'basis':'recording_on_named_edition',
                 'ids':[hits[0]['recording_id']],'named_releases':[rid]}
        filing = ({'release_id':rid, 'position':slot,'tracks':list(slots.values()),'album':meta['album'],
                   'artist':filing_artist,'disc_total':1,'track_totals':{'1':1}} if eponymous else None)
        result.append((proof,filing,rid))
    if not result or len({(p['title'],p['artist'],p['ids'][0]) for p,_,_ in result}) != 1:
        return None
    return result[0]
