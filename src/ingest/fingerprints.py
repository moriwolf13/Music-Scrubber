"""Reduce an organized working album during local fingerprinting, before edition discovery."""
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
from pathlib import Path
import re
import subprocess
import time

from mutagen import MutagenError
from media.streams import open_audio as File
from mutagen.aiff import AIFF
from mutagen.flac import FLAC
from mutagen.wave import WAVE

import audio
import lookup
import mixie_versions as versions
import mixie_events
import mixie_album_defaults
import mixie_delivery_context
import mixie_recording_tags as labels
import mixie_staging as staging
import sort
import tag


def _position(track, leaf):
    disc, _ = tag.parse_disc_number(track.get('disc_number'))
    number, _ = tag.parse_track_number(track.get('track_number'))
    if not disc:
        parent = Path(leaf).parent
        if match := staging.DISC.fullmatch(parent.name):
            disc = int(match[1])
    return int(disc) if disc else None, int(number) if number else None


def _copy_rank(member):
    """At equal lossless quality prefer a disc tag over a larger FLAC file."""
    leaf, (disc, _), quality = member
    lossless, bits, rate, bitrate, tagged_disc, tags = quality
    return -lossless, -bits, -rate, 0 if lossless else -bitrate, not tagged_disc, not disc, -tags, leaf


def _copy_groups(members):
    """A recording deliberately used at two known positions keeps both appearances."""
    known = {(disc or 1, number) for _, (disc, number), _ in members if number}
    by_position = defaultdict(list)
    for leaf, (disc, number), quality in members:
        possible = [pos for pos in known if (not disc or disc == pos[0]) and (not number or number == pos[1])]
        if len(possible) == 1:
            position = possible[0]
        elif number:
            position = (disc or 1, number)
        elif not known:
            position = (disc or 1, None)
        else:
            continue  # The copy could belong to more than one occurrence.
        by_position[position].append((leaf, (disc, number), quality))
    for copies in by_position.values():
        if len(copies) > 1:
            yield [item[0] for item in sorted(copies, key=_copy_rank)]


def _rendition(track):
    # A fingerprint and total duration can agree on two explicitly labelled
    # performances. Keep those alternatives available for edition matching.
    versions = set()
    guests = set()
    for title in track.get('title', ()):
        versions.update(labels._versions({'title': title}))
        for name in re.findall(r'(?:[\[(]\s*|\s+)(?:feat\.?|ft\.?|featuring)\s+([^()\[\]]+)', title, re.I):
            guests.add(labels.name_key(name))
    for credit in track.get('artist') or ():
        feature = labels._FEATURE.search(credit)
        if feature:
            guests.add(labels.name_key(feature[1]))
    return frozenset(versions), frozenset(guests)


def _inspect(path):
    # Only the local decoder and fingerprint tool run in parallel. All catalog
    # access, progress updates, grouping and writes stay on the ingest thread.
    revision = audio._file_revision(path)
    return revision, audio.inspect_audio(path)


def _inspections(rows):
    """Keep at most two local inspections in flight, yielding in album order."""
    pending = deque()
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='mixie-local') as pool:
        for row in rows:
            path = Path(row['path']).absolute()
            pending.append((row, path, pool.submit(_inspect, path)))
            if len(pending) == 2:
                yield pending.popleft()
        yield from pending


def _local_fingerprints(album, folder):
    buckets = defaultdict(list)
    inspected = {}
    next_update = 0
    for index, (row, path, inspection) in enumerate(_inspections(album['tracks']), 1):
        leaf = path.relative_to(folder).as_posix()
        mixie_events.emit('file_progress', phase='Fingerprinting', index=index, total=len(album['tracks']),
                          id=mixie_events.track_key(path), filename=path.name)
        if time.monotonic() >= next_update:
            print(f"Fingerprinting {album['album']} · {index}/{len(album['tracks'])} · {path.name}", flush=True)
            next_update = time.monotonic() + 5
        try:
            revision, (fingerprint, error) = inspection.result()
            # Recheck on consumption, including time spent waiting for a slower track.
            if audio._file_revision(path) != revision:
                raise RuntimeError('Track changed during fingerprinting: ' + path.name)
            if error or fingerprint is None:
                inspected[path] = {'version': 1, 'revision': revision, 'inspection_error': error or 'Invalid audio.'}
                continue
            fp = audio._validated_fingerprint(fingerprint)
            inspected[path] = {'version': 1, 'revision': revision, 'fingerprint': fp, 'evidence': None}
            track = File(path)
            if track is None:
                continue
            info = track.info
            # Staging can put a loose copy inside Disc 1. Reward an actual
            # disc tag ahead of that inferred folder when audio quality ties.
            completeness = sum(bool(row.get(k)) for k in
                               ('title', 'artist', 'album_artist', 'track_number', 'disc_total', 'track_total', 'date'))
            quality = (int(isinstance(track, (FLAC, AIFF, WAVE))),
                       getattr(info, 'bits_per_sample', 0), getattr(info, 'sample_rate', 0),
                       getattr(info, 'bitrate', 0), bool(tag.parse_disc_number(row.get('disc_number'))[0]), completeness)
            # fpcalc durations may be whole seconds. Also require the precise
            # Mutagen duration and channel count, covering differently-ended edits.
            duration = round(info.length * 1000)
            if duration > 0 and info.channels > 0:
                key = (fp['fingerprint'], info.channels)
                buckets[key].append((duration, leaf, _position(row, leaf), quality))
        except (OSError, ValueError, KeyError, MutagenError, subprocess.SubprocessError) as error:
            if path not in inspected and path.exists():
                inspected[path] = {'version': 1, 'revision': audio._file_revision(path), 'inspection_error': str(error)}
    if album['tracks']:
        mixie_events.emit('file_progress', phase='Fingerprinting', index=len(album['tracks']),
                          total=len(album['tracks']), finished=True)
    # Anchor each group at its shortest member. A chain of near durations must
    # never collapse two recordings more than 50 ms apart.
    groups = {}
    for (fingerprint, channels), files in buckets.items():
        anchor = None
        for duration, leaf, position, quality in sorted(files, key=lambda item: (item[0], item[1])):
            if anchor is None or duration - anchor > 50:
                anchor = duration
                group = groups[fingerprint, channels, anchor] = []
            group.append((leaf, position, quality))
    return groups, inspected


def _full_copy(key, best, candidate, folder, *, allow_near=True):
    """Check the entire recording even if fpcalc only sampled the opening."""
    from ingest.ownership import same_audio
    from media.copies import same_waveform
    from media.streams import encoded_digest

    first, second = folder / best[0], folder / candidate[0]
    rate = best[2][2]
    if rate != candidate[2][2] or first.is_symlink() or second.is_symlink():
        return False
    # Most copies differ only in tags. Hash the encoded frames directly so
    # those files never have to pass through a second decoder.
    suffix = first.suffix.lower()
    if suffix in ('.flac', '.mp3') and suffix == second.suffix.lower():
        try:
            with first.open('rb') as left, second.open('rb') as right:
                a, b = encoded_digest(first, left), encoded_digest(second, right)
        except OSError:
            return False
        if a and b:
            return a == b or (allow_near and same_waveform(first, second, rate, key[1]))
    return same_audio(first, second) or (allow_near and same_waveform(first, second, rate, key[1]))


def _slot_buckets(buckets, rows, folder):
    """Compare collisions across fingerprint buckets without scanning unrelated songs."""
    from ingest.ownership import song

    slots = defaultdict(list)
    for key, members in buckets.items():
        for member in members:
            leaf, (disc, number), _ = member
            identity = song(rows[leaf])
            if number and identity and all(identity):
                slots[disc or 1, number, identity, _rendition(rows[leaf])].append((key, member))

    assigned = set()
    for entries in slots.values():
        if len(entries) < 2 or len({key[0] for key, _ in entries}) == 1:
            continue
        ordered = sorted(entries, key=lambda entry: _copy_rank(entry[1]))
        for i, (key, best) in enumerate(ordered):
            leaf = best[0]
            if leaf in assigned:
                continue
            members = [best]
            for other, candidate in ordered[i+1:]:
                other_leaf = candidate[0]
                if (other_leaf in assigned or other[1] != key[1] or abs(other[2] - key[2]) > 50
                        or other[2] < 1000 or key[2] < 1000):
                    continue
                if _full_copy(key, best, candidate, folder):
                    members.append(candidate)
            if len(members) > 1:
                assigned.update(m[0] for m in members)
                yield key, members, True
    for key, members in buckets.items():
        remaining = [m for m in members if m[0] not in assigned]
        if remaining:
            yield key, remaining, False


def _confirmed_copies(leaves, rows, folder, same_audio, unique_slot, *, verify=None):
    """A shared fingerprint shortlists copies. Conflicting version labels need full stream proof."""
    groups = []
    for leaf in leaves:
        label = _rendition(rows[leaf])
        title, conflict = versions.effective_title(rows[leaf])
        marker = versions.master_key(versions.master(title)[1])
        for representative, labels, members in groups:
            other_title, other_conflict = versions.effective_title(rows[representative])
            if conflict or other_conflict or marker != versions.master_key(versions.master(other_title)[1]):
                continue
            if label in labels:
                if verify and not verify(representative, leaf):
                    continue
            elif not (unique_slot and same_audio(folder / representative, folder / leaf)):
                continue
            members.append(leaf)
            labels.add(label)
            break
        else:
            groups.append((leaf, {label}, [leaf]))
    return [members for _, _, members in groups if len(members) > 1]


def _duplicate_position(album, members, rows, folder, same_audio):
    """Reconcile conflicting tags only when a numbered copy and the named tracklist agree."""
    if len(members) < 2:
        return None
    slots = {(disc or 1, number) for _, (disc, number), _ in members}
    if len(slots) < 2 or any(number is None for disc, number in slots):
        return None
    leads = mixie_album_defaults.album_artist(album['tracks'])
    # Inspect the two occurrences here, not unrelated songs from the same album.
    rows = {leaf: rows[leaf] for leaf, _, _ in members}
    names = {labels.name_key(labels._base_title(row['title'][0])) for row in rows.values() if len(row.get('title') or ())==1}
    if (not leads or not all(len(row.get('title') or ())==1 for row in rows.values()) or len(names)!=1 or
            len({_rendition(row) for row in rows.values()}) != 1 or
            len({versions.master_key(versions.master(versions.effective_title(r)[0])[1]) for r in rows.values()}) != 1 or
            any(versions.effective_title(r)[1] for r in rows.values()) or
            len({tuple(labels.name_key(v) for v in row.get('artist') or ()) for row in rows.values()}) != 1):
        return None
    marked = {leaf for leaf, (_,number), _ in members if
              (m := re.match(r'^(\d{1,3})\s*[-.]\s*', Path(leaf).name)) and int(m[1]) == number}
    if len(marked) != 1:
        return None  # two explicitly numbered appearances may be intentional.
    best = next(iter(marked))
    qualities = {leaf:quality[:4] for leaf, _, quality in members}
    if qualities[best] != max(qualities.values()) or not all(
            same_audio(folder/best,folder/leaf) for leaf, _, _ in members if leaf != best):
        return None
    expected = next((disc or 1,n) for leaf,(disc,n),_ in members if leaf == best)
    try:
        ids = lookup.find_exact_album_releases(leads,album['album'])
        found = False
        for _, meta, sequence in mixie_delivery_context._references(ids):
            if (labels.name_key(meta.get('album') or '')!=labels.name_key(album['album'])
                    or not labels._credit_agrees(leads,meta.get('album_artist') or '',{})):
                continue
            occurrences = {pos for pos,t in sequence.items() if labels.name_key(labels._base_title(t['title'])) in names}
            if occurrences and occurrences != {expected}:
                return None
            found |= occurrences == {expected}
        return best if found else None
    except (OSError, ValueError, lookup.musicbrainzngs.MusicBrainzError):
        return None


def _blocked(album, message, requested):
    note = f"{album['album']}: {message}"
    if requested:
        raise ValueError(note)
    print('Duplicate grouping deferred: ' + note, flush=True)
    return {}


def _merged_fields(issue, redirects):
    """Combine compatible edits only after the audio grouping proved the two paths equivalent."""
    result = deepcopy(issue.get('tag_edits') or {})
    tracks = {}
    for path, values in result.get('tracks', {}).items():
        target = redirects.get(path, path)
        chosen = tracks.setdefault(target, {})
        for field, value in values.items():
            if field in chosen and chosen[field] != value:
                raise ValueError(f'Different saved {field} values on copies of {Path(target).name}. '
                                 'Give both copies the same value before grouping.')
            chosen[field] = value
    if tracks:
        result['tracks'] = tracks
    return result


def prepare(album, pinned, related_issues, *, requested=False):
    """Publish a representative-only working folder and return the reusable local inspections."""
    if not album.get('organized') or len(album['tracks']) < 2:
        return {}
    folder = Path(sort.staging_folder).absolute()
    name, = {Path(row['path']).relative_to(folder).parts[0] for row in album['tracks']}
    plans = staging.records()
    transfer_edits = False
    selected_art = None
    prior = related_issues[0] if len(related_issues) == 1 else None
    if name in pinned:
        if name in staging._pinned_albums(plans, []):
            return _blocked(album, 'An existing library or archive receipt owns this staged inventory. '
                            'Recheck its library file or finish backup / cleanup first.', requested)
        if prior is None or set(prior['tracks']) != {
                Path(row['path']).relative_to(folder).as_posix() for row in album['tracks']}:
            return _blocked(album, 'A different review owns files in this folder.', requested)
        import mixie
        import reviewing.questions as questions
        pin = mixie.review_fingerprint(prior)
        draft = prior.get('interpretation') or {}
        if (prior.get('source_fingerprint') != pin or prior.get('review_status') == 'reviewed'
                or draft.get('user_approved') or draft.get('status') not in (None, 'draft')
                or any(prior.get(k) for k in ('decisions','decision')) or questions.held_track(pin)):
            return _blocked(album, 'A saved approval, file choice, or changed source needs attention '
                            'before these copies can be regrouped.', requested)
        chosen_cover = prior.get('artwork_decision') or questions.selected_cover(pin)
        if chosen_cover:
            if chosen_cover.get('kind') != 'review_artwork_file':
                return _blocked(album, 'The existing artwork decision is bound to a source file.', requested)
            mixie._review_artwork_snapshot(chosen_cover)
            selected_art = chosen_cover
        if (draft or prior.get('chosen_edition')) and not requested:
            return _blocked(album, 'Open Review and check the copies before replacing this release draft.', False)
        transfer_edits = True
    if requested and prior is None:
        raise ValueError('Refresh this album before checking duplicate files.')
    folder = folder / name
    plan = plans[name]
    buckets, inspected = _local_fingerprints(album, folder)
    if sort.file_manifest(folder) != plan['payload_hashes']:
        raise RuntimeError('Working album changed during fingerprinting: ' + name)
    if any(audio._file_revision(path) != entry['revision'] for path, entry in inspected.items()):
        raise RuntimeError('A fingerprinted track changed: ' + name)
    updated = deepcopy(plan)
    sources = {}
    removed = set()
    grouped = []
    import ingest.ownership as ownership
    standalone = ownership.single(album)
    rows = {Path(row['path']).relative_to(folder).as_posix(): row for row in album['tracks']}
    recordings_by_slot = defaultdict(set)
    for key, members in buckets.items():
        for leaf, (disc, number), quality in members:
            if number:
                recordings_by_slot[disc or 1, number].add(key[0])
    for key, members, compared in _slot_buckets(buckets, rows, folder):
        if not compared and standalone and len(members)>1:
            # A single can inherit its position on the parent album. Validate the
            # complete streams before collapsing copies at different positions.
            first = folder/members[0][0]
            if all(ownership.same_audio(first,folder/m[0]) for m in members[1:]):
                members=[(leaf,(1,1),quality) for leaf,position,quality in members]

        fingerprint = key[0]
        confirmed = None if standalone else _duplicate_position(album, members, rows, folder, ownership.same_audio)
        if compared:
            # _slot_buckets checked every file against this exact winner.
            groups = [[m[0] for m in members]]
        elif confirmed:
            groups = [[confirmed] + [leaf for leaf, _, _ in members if leaf != confirmed]]
        else:
            groups = _copy_groups(members)
        # Check each proposed copy against its own representative. If an
        # alternate ending differs, it can still have copies of its own.
        by_name = {m[0]: m for m in members}

        def verify(first, second):
            if compared or confirmed:
                return True
            # A shared fingerprint alone can cover a different credit or a
            # reprise. Limit near matches to the same named and numbered song.
            name = ownership.song(rows[first])
            allow_near = bool(name and all(name) and name == ownership.song(rows[second])
                              and all(by_name[leaf][1][1] for leaf in (first, second)))
            return _full_copy(key, by_name[first], by_name[second], folder, allow_near=allow_near)

        for group in groups:
            slots = [_position(rows[leaf], leaf) for leaf in group]
            unique_slot = all(n and recordings_by_slot[d or 1,n] == {fingerprint} for d,n in slots)
            for copies in _confirmed_copies(group, rows, folder, ownership.same_audio, unique_slot, verify=verify):
                winner, *duplicates = copies
                grouped.append((winner, duplicates, _position(rows[winner], winner)))
                origins = {}
                for leaf in copies:
                    primary = plan['origins'][leaf]
                    for source_path in plan['tracks'][leaf]:
                        source, member = source_path.split('/', 1)
                        if source not in sources:
                            record = sort.staging_provenance(source, verify_payload=False)
                            if not record or record.get('transaction_id') != plan['transactions'][source]:
                                raise RuntimeError('Original download occurrence changed: ' + source)
                            sources[source] = record
                        digest = sources[source]['payload_hashes'][member]
                        if source_path == primary and digest != plan['payload_hashes'][leaf]:
                            raise RuntimeError('Fingerprint no longer refers to this physical original.')
                        origins[source_path] = digest
                updated['tracks'][winner] = sorted(origins)
                proofs = updated.setdefault('fingerprint_copies', {})
                proofs[winner] = {'fingerprint_sha256': hashlib.sha256(fingerprint.encode()).hexdigest(),
                                  'sources': origins}
                for leaf in duplicates:
                    removed.add(leaf)
                    for field in ('tracks', 'payload_hashes', 'origins', 'unfiled', 'fingerprint_copies'):
                        if field in updated:
                            updated[field].pop(leaf, None)
    if not removed:
        return inspected
    redirects = {name + '/' + duplicate: name + '/' + winner for winner, copies, _ in grouped
                 for duplicate in copies}
    carry = transfer_edits or (requested and prior is not None)
    if carry:
        import mixie
        try:
            edits = _merged_fields(prior, redirects)
        except ValueError as error:
            return _blocked(album, str(error), requested)
    staging.checked_plan(name, updated)
    with sort._staging_lock():
        if staging.records().get(name) != plan or sort.file_manifest(folder) != plan['payload_hashes']:
            raise RuntimeError('Staged album changed before duplicate copies could be filed.')
        intent = staging._location().with_name('album-replacement.json')
        if intent.exists():
            raise RuntimeError('Another staged album update needs recovery.')
        change = {'old': {name: plan}, 'added': {name: updated}, 'reviews': related_issues,
                  'representatives_only': True}
        if carry:
            if selected_art:
                change['selected_cover'] = selected_art
            change['copy_redirects'] = redirects
            change['carry_duplicate_fields'] = True
            change['merged_fields'] = edits
            change['review_evidence_current'] = prior.get('source_fingerprint') == mixie.review_fingerprint(prior)
        sort._atomic_json(intent, change)
        staging._finish_replan()
    # The replacement copied surviving files from their exact pinned originals.
    # Rebind this pass's evidence only after checking the published file hashes.
    if sort.file_manifest(folder) != updated['payload_hashes']:
        raise RuntimeError('Representative tracks changed during publication.')
    album['tracks'] = [r for r in album['tracks'] if Path(r['path']).relative_to(folder).as_posix() not in removed]
    album['folder'] = Path(album['tracks'][0]['path']).parent
    if carry:
        album['_grouped_review_edits'] = True
    for winner, duplicates, (disc, number) in grouped:
        slot = f'disc {disc or 1}, track {number}' if number else 'same recording'
        names = ', '.join(Path(name).name for name in duplicates)
        note = f'{slot} · kept {Path(winner).name} · grouped {names}'
        print(f'Confirmed duplicate in {album["album"]}: {note}', flush=True)
        mixie_events.emit('duplicates_grouped', album_id=mixie_events.album_key(album), label=note)
    print(f"Grouped {len(removed)} duplicate track(s) in {album['album']}. "
          f"{len(album['tracks'])} track(s) continue to identification.", flush=True)
    return {path: {**entry, 'revision': audio._file_revision(path)} for path, entry in inspected.items()
            if path.relative_to(folder).as_posix() not in removed}
