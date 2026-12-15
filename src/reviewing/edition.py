"""Choose an edition and map its tracks in either review interface."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import re
from uuid import UUID

import lookup
import mixie_config
import mixie_delivery_context as delivery
import mixie_recording_tags as labels
import review
import tag
from ingest import edition_match as match


def identifier(raw):
    text = str(raw or '').strip().rstrip('/')
    match = re.fullmatch(r'https://musicbrainz\.org/release/([a-fA-F0-9-]+)', text)
    try:
        return str(UUID(match[1] if match else text))
    except ValueError as error:
        raise ValueError('Enter a MusicBrainz release ID or release URL.') from error


def _named(album, row):
    name = row.get('title') or row.get('album') or ''
    return (match.same_album(match.album_key(album), match.album_key(name))
            or delivery._album_matches(album, {'album': name, 'disambiguation': row.get('disambiguation')}))


def candidates(issue):
    details = issue.get('details') or {}
    items = {r['release_id']:dict(r) for r in details.get('releases', ()) if r.get('release_id')}
    for track in details.get('tracks', ()):
        for rec in [track.get('details'), *((track.get('evidence') or {}).get('recordings') or {}).values()]:
            for label in (rec or {}).get('release-list') or ():
                key = label.get('id')
                if key in items:
                    if label.get('status'):
                        items[key]['catalog_status'] = label['status']
                    countries = set(mixie_config.release_countries(items[key])) | set(mixie_config.release_countries(label))
                    if countries:
                        items[key]['countries'] = sorted(countries)
                    for name in ('title','date','country','disambiguation','artist-credit','artist-credit-phrase'):
                        if label.get(name) and not items[key].get(name):
                            items[key][name] = label[name]
    preferred = mixie_config.load()['release_region']
    def priority(row):
        title = tag._normalize_label(row.get('title') or '')
        wanted = tag._normalize_label(issue['album'])
        named = _named(issue['album'], row)
        return (not (named or title and (wanted == title or wanted.startswith(title+' (') or wanted.startswith(title+' ['))),
                -len(row.get('matched') or {}), mixie_config.region_rank(row, preferred),
                title, row.get('date') or '', row['release_id'])
    return sorted(items.values(), key=priority)


def _listing(row, records, album):
    """Combine only complete lists with the same recordings in the same slots."""
    title = match.album_key(row.get('title') or row.get('album'))
    if (not title[0] or row.get('errors') or row.get('tracklist_complete') is not True
            or not row.get('tracklist') or row.get('catalog_status') not in (None, 'Official')):
        return None
    tracks, lengths, ratings = {}, {}, set()
    for track in row['tracklist']:
        pos = tuple(lookup._positive_integer(track.get(k)) for k in ('disc', 'number'))
        rid = track.get('recording_id')
        length = lookup._positive_integer(track.get('length'))
        credit = review._credit(track)
        if (None in pos or pos in tracks or not rid or not length or not credit or not track.get('title')):
            return None
        record = records.get(rid) or {}
        printed = dict(track, disambiguation=track.get('recording_disambiguation') or '')
        version = match.version_key(printed)
        ratings.update((version[0] | match.version_key(record)[0]) & match.RATINGS)
        tracks[pos] = (rid, match.printed_key(track['title'], record.get('title') or track.get('recording_title')),
                       match.credit_key(credit, review._credit(record)), version)
        lengths[pos] = length
    mapped = tuple(sorted((str(k), str(v)) for k, v in (row.get('matched') or {}).items()))
    key = (album if match.same_album(title, album) else title, labels.name_key(review._credit(row)),
           match.edition_key(row, ratings), tuple(sorted(tracks.items())), mapped)
    return key, lengths


def _shortlist(issue, choices):
    """Hide sparse appearances on other albums only with a complete named alternative."""
    tracks = (issue.get('details') or {}).get('tracks', ())
    if len(choices) <= 8 or len(tracks) < 3:
        return choices
    hits = [set((t.get('evidence') or {}).get('recordings') or {}) for t in tracks]
    if not all(hits):
        return choices

    def support(row):
        ids = {t.get('recording_id') for t in row.get('tracklist') or ()}
        return max(len(row.get('matched') or {}), sum(bool(ids & heard) for heard in hits))

    if not any(_named(issue['album'], row) and row.get('tracklist_complete') and not row.get('errors')
               and support(row) == len(hits) for row in choices):
        return choices
    return [row for row in choices
            if _named(issue['album'], row) or row['release_id'] == issue.get('chosen_edition')
            or not row.get('title') or not row.get('tracklist_complete') or row.get('errors')
            or 2 * support(row) >= len(hits)]


def options(issue):
    """Present a short list but keep every exact ID available for manual selection."""
    rows = candidates(issue)
    records = {}
    for track in (issue.get('details') or {}).get('tracks', ()):
        records.update((track.get('evidence') or {}).get('recordings') or {})
    album = match.album_key(issue['album'])
    groups, by_key = [], {}
    for row in rows:
        listing = _listing(row, records, album)
        if not listing:
            groups.append([row])
            continue
        key, lengths = listing
        for members, low, high in by_key.setdefault(key, []):
            # Compare with both extremes so a string of rounding differences
            # cannot turn into a substantially different song length.
            if all(high[p] - match.ROUNDING_MS <= t <= low[p] + match.ROUNDING_MS for p, t in lengths.items()):
                members.append(row)
                for p, t in lengths.items():
                    low[p], high[p] = min(low[p], t), max(high[p], t)
                break
        else:
            members = [row]
            by_key[key].append((members, lengths.copy(), lengths.copy()))
            groups.append(members)
    selected = issue.get('chosen_edition')
    compact = []
    for members in groups:
        first = next((r for r in members if r['release_id'] == selected), members[0])
        compact.append(dict(first, edition_count=len(members)))
    return _shortlist(issue, compact), rows


def label(row):
    count = row.get('edition_count', 1)
    prefix = f'{count} editions · ' if count > 1 else ''
    return (f"{prefix}{review._release_label(row)} · {len(row.get('tracklist') or [])} tracks · "
            f"{len(row.get('matched') or {})} mapped · {row['release_id'][:8]}")


def remote_rows(decision):
    return {(int(t['disc']), int(t['number'])):t for t in decision.get('release_tracks', ())}


def assign(decision, relative, track, row):
    pos = (int(track['disc']),int(track['number']))
    credit = (review._credit(track) or track.get('artist') or
              ' & '.join(row.get('artist') or ()) or decision.get('album_artist'))
    if not isinstance(credit,str) or not credit.strip():
        raise ValueError('An artist credit is required for this track.')
    decision['tracks'][relative] = dict(disc=pos[0], number=pos[1], title=track['title'],
                                         recording_id=track['recording_id'], artist=credit)


def edition_draft(issue, mapping, fp, selected, tracks, row, metadata):
    """Build the same editable album and track tags for both review interfaces."""
    details = issue.get('details') or {}
    recorded = {}
    for evidence in details.get('tracks', ()):
        for rec in ((evidence.get('evidence') or {}).get('recordings') or {}).values():
            if isinstance(rec, dict) and rec.get('id') and review._credit(rec):
                recorded[rec['id']] = review._credit(rec)
    artist = (metadata.get('album_artist') or review._credit(row) or
              next((' & '.join(r.get('album_artist') or r.get('artist') or ()) for r in mapping.values()),''))
    draft = dict(status='draft',user_approved=False,independently_verified=False,
                 source_fingerprint=fp,release_id=selected,release_tracks=tracks,
                 partial=False,tracks={},album=metadata.get('album') or row.get('title') or issue['album'],
                 album_artist=artist)
    for field in ('date','genre'):
        value = ((metadata.get('original_release_date') or metadata.get('date') or row.get('date'))
                 if field=='date' else metadata.get(field))
        if value and str(value).casefold()!='unknown':
            try:
                draft.update(tag.validate_manual_metadata({field:value}))
            except ValueError:
                pass
    positions = {pos: dict(t, artist=recorded[t['recording_id']]) if t.get('recording_id') in recorded
                 and not review._credit(t) and not t.get('artist') else t for pos,t in remote_rows(draft).items()}
    from mixie_versions import paired_tracks, same_master_slot
    with_paths = [dict(r,path=r.get('path') or path) for path,r in mapping.items()]
    pairs = paired_tracks(with_paths)
    proposed_masters = {}
    blocked = set()
    for path, local in mapping.items():
        title = pairs.get(Path(local.get('path') or path).resolve())
        if not title:
            continue
        blocked.add(path)
        matches = [pos for pos,remote in positions.items()
                   if same_master_slot(title, ' & '.join(local.get('artist') or ()), remote)]
        if len(matches)==1:
            proposed_masters[path] = matches[0]
    count = Counter(proposed_masters.values())
    claimed = set()
    for path,pos in proposed_masters.items():
        if count[pos]==1:
            assign(draft,path,positions[pos],mapping[path])
            claimed.add(pos)
    master_paths = set(blocked)
    prior_ids = {path: t['recording_id'] for path,t in (issue.get('interpretation') or {}).get('tracks', {}).items()
                 if t.get('recording_id')}
    for evidence in details.get('tracks', ()):
        assessment = evidence.get('assessment') or {}
        if assessment.get('status') != 'verified' or assessment.get('complete') is not True or assessment.get('errors'):
            continue
        ids = {c['recording_id'] for c in assessment.get('candidates', ()) if c.get('status') == 'verified'
               and c.get('recording_id') and c['recording_id'] == (c.get('details') or {}).get('id')}
        if len(ids) == 1:
            prior_ids.setdefault(evidence['path'], ids.pop())
    proposals = {}
    for path, recording in prior_ids.items():
        slots = [pos for pos,t in positions.items() if t['recording_id'] == recording]
        if path in mapping and path not in master_paths:
            blocked.add(path)
            if len(slots) == 1:
                proposals[path] = slots[0]
    old_positions = {(int(t['disc']),int(t['number'])):t.get('recording_id') for t in row.get('tracklist') or ()
                     if str(t.get('disc','')).isdigit() and str(t.get('number','')).isdigit()}
    for raw,path in (row.get('matched') or {}).items():
        try:
            pos = tuple(map(int,json.loads(raw)))
        except (TypeError,ValueError):
            continue
        if path in mapping and path not in master_paths and pos in positions and old_positions.get(pos) == positions[pos]['recording_id']:
            if path not in prior_ids or prior_ids[path] == old_positions[pos]:
                proposals[path] = pos
                blocked.add(path)
    counts = Counter(proposals.values())
    for path, pos in proposals.items():
        if counts[pos] == 1 and pos not in claimed:
            assign(draft, path, positions[pos], mapping[path])
            claimed.add(pos)
    # Offer one-to-one title matches only. The user previews the complete mapping before Apply.
    def key(name):
        return tag._normalize_label(name)
    names = {p:key(r['title'][0]) for p,r in mapping.items() if len(r.get('title') or ())==1 and p not in blocked}
    counts = Counter(names.values())
    for path,title in names.items():
        opts = [t for pos,t in positions.items() if pos not in claimed and key(t['title'])==title]
        if counts[title]==1 and len(opts)==1:
            assign(draft,path,opts[0],mapping[path])
            claimed.add((int(opts[0]['disc']),int(opts[0]['number'])))
    # A guest can be printed beside the track title or in its artist credit.
    # Require a unique match from both directions, including the named guest and version.
    choices = {}
    for path in names.keys() - draft['tracks'].keys():
        local = mapping[path]
        source = labels.guest_key(local['title'][0], ' & '.join(local.get('artist') or ()))
        if not source[2]:
            continue
        slots = [pos for pos, track in positions.items() if pos not in claimed and
                 labels.guest_key(track['title'], review._credit(track) or track.get('artist') or artist) == source
                 and labels._versions(track) == labels._versions({'title': local['title'][0]})]
        if len(slots) == 1:
            choices[path] = slots[0]
    counts = Counter(choices.values())
    for path, pos in choices.items():
        if counts[pos] == 1:
            assign(draft, path, positions[pos], mapping[path])
    return draft


def choose(service, issue, issues, selected, *, relative=None, position=None):
    import reviewing.decisions as ui
    fp = service.review_fingerprint(issue)
    details = issue.get('details') or {}
    if any(pin not in (None,fp) for pin in (issue.get('source_fingerprint'),details.get('source_fingerprint'))):
        raise ValueError('The staged files changed. Run Auto-Ingest for current evidence.')
    mapping = ui._view(service,issue)
    selected = identifier(selected)
    if relative is not None:
        draft = deepcopy(issue.get('interpretation') or {})
        if (relative not in mapping or draft.get('release_id') != selected or
                issue.get('chosen_edition') != selected or draft.get('source_fingerprint') != fp):
            raise ValueError('Select the current edition and a staged track.')
        positions = remote_rows(draft)
        target = positions.get(tuple(position))
        if target is None:
            raise ValueError('Select a valid edition track.')
        # Reassigning a slot sends its previous occupant back to the unmapped list.
        draft['tracks'] = {p:t for p,t in draft['tracks'].items() if (t['disc'],t['number']) != tuple(position)}
        assign(draft,relative,target,mapping[relative])
    else:
        row = next((r for r in candidates(issue) if r['release_id']==selected),{})
        tracks = row.get('tracklist') if row.get('tracklist_complete') else None
        if not tracks:
            tracks = review._fetch_tracklist(selected)
        tracks = review._tracklist(tracks,online=True)
        metadata = {}
        try:
            fetched = lookup.get_release_metadata(selected) or {}
            if fetched.get('release_id') == selected:
                metadata = fetched
        except (ValueError, OSError, lookup.musicbrainzngs.MusicBrainzError):
            pass
        draft = edition_draft(issue, mapping, fp, selected, tracks, row, metadata)
    old = issue.get('interpretation') or {}
    if (old.get('status') == 'pending_application' and old.get('source_fingerprint') == fp
            and {k:v for k,v in draft.items() if k not in ('status','user_approved','partial')} ==
                {k:v for k,v in old.items() if k not in ('status','user_approved','partial')}):
        return f"{draft['album']} · existing approval retained."
    draft.update(status='draft',user_approved=False)
    draft['partial']=len(mapping)<len(draft['release_tracks'])
    inventory = {p:Path(r['path']) for p,r in mapping.items()}
    review._validate_decision(draft,inventory,fp)
    if service.review_fingerprint(issue)!=fp:
        raise ValueError('The delivery changed while selecting its edition.')
    updated={**issue,'chosen_edition':selected,'source_fingerprint':fp,'interpretation':draft,'review_status':'needs_review'}
    for field in ('review_disc_totals','reopened_offline_review'):
        updated.pop(field,None)
    service.save_review_queue([updated if old is issue else old for old in issues])
    issue.clear()
    issue.update(updated)
    return f"{draft['album']} · {len(draft['tracks'])}/{len(mapping)} staged tracks mapped. Preview before approval."


def terminal(service, issue, issues):
    choices, full = options(issue)
    while True:
        for n, row in enumerate(choices, 1):
            print(f'{n}. {label(row)}')
        if len(choices) < len(full):
            print(f'Type all to show all {len(full)} editions.')
        value = input('Release number, MusicBrainz release ID or URL (Enter to return): ').strip()
        if value.casefold() != 'all':
            break
        choices = full
    if not value:
        return
    if value.isdecimal():
        if not 1 <= int(value) <= len(choices):
            raise ValueError('Select one of the listed releases.')
        value=choices[int(value)-1]['release_id']
    print(choose(service,issue,issues,value))
    while True:
        draft=issue['interpretation']
        paths=list(issue['tracks'])
        for n,p in enumerate(paths,1):
            t=draft['tracks'].get(p)
            print(f"{n}. {Path(p).name}  →  " + (f"{t['disc']}.{t['number']} {t['title']}" if t else 'Choose a track'))
        pick=input('Staged track number to change (Enter to finish): ').strip()
        if not pick:
            return
        if not pick.isdecimal() or not 1<=int(pick)<=len(paths):
            continue
        tracks=list(remote_rows(draft).items())
        for i,(pos,t) in enumerate(tracks,1):
            print(f"{i}. {pos[0]}.{pos[1]}  {t['title']}")
        number=input('Edition track number from this list: ').strip()
        if number.isdecimal() and 1<=int(number)<=len(tracks):
            print(choose(service,issue,issues,draft['release_id'],relative=paths[int(pick)-1],position=tracks[int(number)-1][0]))
