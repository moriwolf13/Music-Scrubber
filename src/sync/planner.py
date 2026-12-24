"""Read-only Sync planning. No provider, fingerprint or library write operations."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
import shutil
import hashlib
import re

from mixie_versions import preferred_credit
from sync.credits import lead_artists, player_tags

from mutagen import MutagenError

import constants
import mixie_config as config
from sync.devices import Device, Options, digest, inventory
from sync.files import Entry, checksum, folded, relative, roots, scan
from sync.music import AUDIO, LOSSLESS, Track, destinations, front_cover, norm, read, transform

WRITES = {'Copy', 'Update', 'Replace', 'Move', 'Mirror', 'Trash', 'Inbox', 'Upgrade'}
DANGER = {'Mirror', 'Trash', 'Replace', 'Update'}
INCOMING = {'Upgrade', 'Inbox'}


@dataclass(frozen=True)
class Action:
    kind: str
    key: str
    target: str
    reason: str
    group: str = ''
    artist: str = ''
    source: Entry | None = None
    existing: Entry | None = None
    selected: bool = False
    old_hash: str = ''
    cover: bool = False
    cover_bytes: int = 0
    display_artist: str = ''
    display_album: str = ''

    @property
    def amount(self):
        if self.kind == 'Trash':
            return int(self.key)
        if self.kind == 'Mirror':
            return self.existing.size
        if self.kind == 'Move' or not self.source:
            return 0
        return self.cover_bytes if self.cover else self.source.size


@dataclass
class Plan:
    library: Path
    inbox: Path
    device: Device
    trash: Device | None
    options: Options
    prior: dict
    files: dict
    remote: dict
    trash_files: dict
    tracks: dict = field(default_factory=dict)
    actions: list = field(default_factory=list)
    known: dict = field(default_factory=dict)
    missing: set = field(default_factory=set)
    excluded: set = field(default_factory=set)
    warnings: list = field(default_factory=list)
    free: int = 0
    minimum: int = 0
    library_id: tuple = ()
    artist_groups: dict = field(default_factory=dict)
    moved_sources: dict = field(default_factory=dict)

    @property
    def library_key(self):
        return digest([str(self.library), self.library_id])

    def selection(self):
        return {i for i, a in enumerate(self.actions) if a.selected}

    def space(self, selection):
        """Peak extra bytes, including temporary copies before replacement."""
        delta = peak = recovered = incoming = 0
        batches = defaultdict(list)
        for i in sorted(selection):
            a = self.actions[i]
            if a.kind in INCOMING:
                incoming += a.amount
            elif a.kind == 'Trash':
                recovered = a.amount
            elif a.kind in ('Copy', 'Replace', 'Update'):
                batches[a.group].append(a)
        for batch in batches.values():
            peak = max(peak, delta + batch_space(batch))
            delta += sum(a.amount - (a.existing.size if a.existing else 0) for a in batch)
        deficit = max(0, peak + self.minimum - self.free - recovered) if peak else 0
        return peak, deficit, incoming

    def add(self, kind, key, target, reason, source=None, existing=None, *,
            track=None, active=False, old_hash='', cover=False):
        track = track or self.tracks.get(key)
        group = track.edition if track else ''
        display = track.on_player if track else None
        artist = norm(display.credit) if display else ''
        cover_bytes = 0
        if cover and kind in ('Copy', 'Update', 'Replace'):
            try:
                cover_bytes = len(front_cover(source, self.options))
            except (ValueError, OSError, MutagenError) as exc:
                kind, active, reason = 'Conflict', False, f'Cannot export cover: {exc}'
        if existing and kind in ('Move', 'Replace', 'Update'):
            old = str(existing.path.relative_to(self.device.root))
            if old != target:
                reason += f' · From {old}'
        if not cover and track and track.player_tags and kind in ('Copy', 'Update', 'Replace'):
            reason += f' · {display.artist} — {display.title} · Album artist {display.credit}'
        self.actions.append(Action(kind, key, target, reason, group, artist, source, existing,
                                   active, old_hash, cover, cover_bytes,
                                   display.credit if display else '', track.album if track else ''))


def batch_space(actions):
    """Reserve space in transfer order, reclaiming replaced copies only after verification."""
    delta = peak = 0
    for a in actions:
        if a.kind in ('Copy', 'Replace', 'Update'):
            peak = max(peak, delta + a.amount)
            delta += a.amount - (a.existing.size if a.existing else 0)
    return peak


def library_identity(root):
    s = root.stat()
    return s.st_dev, s.st_ino


def policy(track, options, cover=False):
    if cover:
        return digest(['cover', options.resolution])
    fields = [options.artwork, options.resolution, options.omit_single_disc, track.discs]
    if track.compilation_fix:
        fields.append('Various Artists')
    if track.player_tags:
        fields.append(track.player_tags)
    if options.replaygain:
        from sync.loudness import VERSION
        fields.append(VERSION)
    return digest(fields)


def same_edition(previous, track):
    if previous == track.edition:
        return True
    # Only the artist alias can change. The album and release must still match.
    credit, sep, rest = (previous or '').partition(' / ')
    return bool(sep and norm(preferred_credit(credit)) == norm(track.credit)
                and rest == ' / '.join((norm(track.album), norm(track.release))))


def fingerprint(entry, track=None):
    return [entry.size, entry.revision[3], track.metadata if track else '']


def track_summary(entry, track):
    if not track:
        return None
    # Cache actual tags only. Profile and artist preferences can change independently.
    values = {key: value for key, value in vars(track).items() if key not in ('file', 'player_tags')}
    values['extra_artists'] = list(track.extra_artists)
    values['extra_credits'] = list(track.extra_credits)
    # Album-level disc counts are recomputed even if another disc was removed.
    values['discs'] = track.file_discs
    return dict(revision=list(entry.revision), tags=values, check=digest([entry.revision, values]))


def cached_track(entry, summary):
    if not isinstance(summary, dict) or summary.get('revision') != list(entry.revision):
        return None
    values = summary.get('tags')
    # An older summary kept only the first artist. Never reuse it as a
    # complete credit, including after a run with guest titles disabled.
    if (not isinstance(values, dict) or 'player_tags' in values or 'extra_artists' not in values
            or summary.get('check') != digest([entry.revision, values])):
        return None
    try:
        t = Track(file=entry, **values)
        if 'compilation_fix' not in values and 'Various Artists' in (t.artist, t.credit):
            # Old inventories kept the display spelling, not the actual tag.
            return None
        return replace(t, credit=preferred_credit(t.credit), artist=preferred_credit(t.artist),
                       extra_artists=tuple(t.extra_artists), extra_credits=tuple(t.extra_credits))
    except TypeError:
        return None


def collect(files, plan, progress, local=False):
    items = [(k, v) for k, v in files.items() if v.path.suffix.lower() in AUDIO]
    tracks = {}
    summaries = {}
    mode = plan.options.verification
    if mode == 'Quick' or (local and mode == 'Standard'):
        for name, record in plan.prior['files'].items():
            if record.get('library') == plan.library_key and not name.startswith('@cover/'):
                key = name if local else record['target']
                summaries[key] = record.get('source_info' if local else 'device_info')
    for i, (key, entry) in enumerate(items):
        progress('Reading library' if local else 'Reading device', i + 1, len(items), key)
        try:
            entry.verify()
            tracks[key] = cached_track(entry, summaries.get(key)) or read(entry)
            entry.verify()
        except (OSError, MutagenError, ValueError, TypeError, OverflowError) as ex:
            if local:
                raise ValueError(f'Cannot safely inventory library file {key}: {ex}') from ex
            plan.add('Conflict', '', key, f'Unreadable audio: {ex}')
    # Some rips only have a disc number, and disc 1 has no disc total.
    discs = defaultdict(lambda: 1)
    for t in tracks.values():
        discs[t.edition] = max(discs[t.edition], t.discs)
    return {k: replace(t, discs=discs[t.edition]) for k, t in tracks.items()}


def _same_stream(source, candidate):
    """Consult encoded packets only for ambiguous, tag-matched, existing device tracks."""
    from mixie_library_merge import identical_encoded_audio
    try:
        return identical_encoded_audio(source.path, candidate.path)
    except (RuntimeError, OSError, ValueError):
        return False


def _album_covers(plan, outputs):
    """One external front per album folder. Never assign an arbitrary cover to a flat collection."""
    folders = defaultdict(list)
    for key, target in outputs.items():
        folders[Path(target).parent].append(key)
    indexed = {folded(k): v for k, v in plan.files.items()}
    for folder, keys in folders.items():
        if len({plan.tracks[k].edition for k in keys}) != 1:
            plan.warnings.append(f'Multiple albums in {folder}. Skipping shared cover.jpg.')
            continue
        image = None
        parents = sorted({Path(k).parent for k in keys})
        album_roots = sorted({p.parent for p in parents if p.parent != Path('.')
                              and re.fullmatch(r'(?:disc|disk|cd)[ ._-]*\d+(?:\s+of\s+\d+)?', p.name, re.I)})
        for parent in dict.fromkeys(album_roots + parents):
            for name in ('cover.jpg', 'cover.jpeg', 'cover.png', 'folder.jpg', 'folder.png',
                         'front.jpg', 'front.png', 'cover.webp'):
                image = indexed.get(folded(parent / name))
                if image:
                    break
            if image:
                key = keys[0]
                break
        if not image:
            key = next((k for k in keys if plan.tracks[k].image_size), None)
            if not key:
                continue
            image = plan.tracks[key].file
        target = str(folder / 'cover.jpg')
        yield '@cover/' + target, target, image, plan.tracks[key]


def _cover_jobs(plan, outputs):
    """Let one verified, managed cover follow its album during a layout change."""
    covers = list(_album_covers(plan, outputs))
    counts = Counter(track.edition for _, _, _, track in covers)
    wanted = {key for key, _, _, _ in covers}
    old = defaultdict(list)
    for key, row in plan.prior['files'].items():
        if (key.startswith('@cover/') and key not in wanted and row.get('owned')
                and row.get('library') == plan.library_key
                and Path(row['target']).name.casefold() == 'cover.jpg'):
            old[row.get('group')].append(key)
    for key, target, source, track in covers:
        candidates = old[track.edition]
        if len(candidates) == counts[track.edition] == 1 and key not in plan.prior['files']:
            key = candidates[0]
        yield key, target, source, track, True


def _pending(plan):
    index = defaultdict(list)
    for root in (plan.inbox, config.ROOT / constants.staging_folder_name):
        for entry in scan(root, strict=False).values():
            if entry.path.suffix.lower() in AUDIO:
                index[entry.size].append(entry)
    return index


def _match_artist_moves(plan):
    """Match a change of library artist directory, leaving the saved inventory intact.

    A candidate still needs the original source and device checksums before
    any update. Never choose between multiple copies of an album.
    """
    previous = plan.prior['files']
    if not plan.options.featured_titles or not previous:
        return previous
    old = defaultdict(list)
    new = defaultdict(list)
    for key, row in previous.items():
        parts = Path(key).parts
        if (len(parts) >= 3 and not key.startswith('@cover/') and key not in plan.files
                and row.get('library') == plan.library_key):
            old[parts[1:], row.get('group')].append(key)
    for key, track in plan.tracks.items():
        parts = Path(key).parts
        if len(parts) >= 3 and key not in previous and track.player_tags:
            new[parts[1:], track.edition].append(key)
    previous = dict(previous)
    for signature in old.keys() & new.keys():
        if len(old[signature]) == len(new[signature]) == 1:
            source, = new[signature]
            former, = old[signature]
            plan.moved_sources[source] = former
            previous[source] = previous.pop(former)
            if 'track:' + former in plan.excluded:
                plan.excluded.add('track:' + source)
    return previous


def preview(destination, options=None, progress=lambda *_: None):
    options = options or Options()
    library, inbox, device, trash = roots(destination, options)
    prior = inventory(device)
    files = scan(library)
    remote = scan(device.root)
    waste = scan(trash.root, trash=True) if trash and options.empty_trash else {}
    plan = Plan(library, inbox, device, trash, options, prior, files, remote, waste)
    plan.library_id = library_identity(library)
    plan.excluded = set(prior['excluded'])
    usage = shutil.disk_usage(device.root)
    if not usage.total:
        raise ValueError('No capacity information for this storage.')
    plan.free, plan.minimum = usage.free, options.minimum(usage.total)
    plan.tracks = collect(files, plan, progress, local=True)
    if options.featured_titles:
        plan.artist_groups = lead_artists(library, options.featured_leads)
        counts = Counter(t.edition for t in plan.tracks.values())
        for key, track in plan.tracks.items():
            multi = max(track.discs, track.total, track.number, counts[track.edition]) > 1
            tags = player_tags(track, key, plan.artist_groups, multi_track=multi)
            if tags:
                plan.tracks[key] = replace(track, player_tags=tags)
    # Old layouts and the new player view can both identify a recording.
    views = {key: track.on_player for key, track in plan.tracks.items()}
    if not plan.tracks:
        if options.mode == 'Mirror' or options.empty_trash:
            raise ValueError('Music Library is empty. Mirror and trash cleanup are disabled.')
        plan.warnings.append('Empty Music Library. Only device discoveries can be copied to Inbox.')
    other = collect(remote, plan, progress)
    if options.empty_trash and not waste:
        plan.warnings.append('No approved trash contents found. Skipping cleanup.')
    if waste:
        size = sum(v.size for v in waste.values())
        plan.add('Trash', str(size), str(trash.root), f'Permanently empty {len(waste)} files', active=True)

    by_name = defaultdict(list)
    by_tag = defaultdict(list)
    local_slots = defaultdict(list)
    for key in remote:
        by_name[folded(key)].append(key)
    for key, track in other.items():
        by_tag[track.slot].append(key)
    for key, t in plan.tracks.items():
        local_slots[t.slot].append(t)
        if views[key].slot != t.slot:
            local_slots[views[key].slot].append(views[key])
    previous = _match_artist_moves(plan)
    library_key = plan.library_key
    if any(row.get('library') != library_key for row in previous.values()):
        plan.warnings.append('The library location changed. Copies from the other library are protected.')
    managed = {}
    # FAT can keep the spelling of a directory created by an earlier sync.
    # Connect the saved target to the spelling returned by this scan. The
    # inventory stays immutable, and any move still requires a byte check.
    scanned_targets = {}
    ambiguous = set()
    for key, row in previous.items():
        rel = str(relative(row['target']))
        paths = by_name.get(folded(rel), [])
        if (any(p in managed for p in paths or [rel])
                or not isinstance(row.get('sha'), str) or len(row['sha']) != 64):
            raise ValueError('Duplicate or invalid path in sync inventory.')
        if len(paths) > 1:
            ambiguous.add(key)
            for path in paths:
                managed[path] = key
            continue
        if paths:
            rel, = paths
        managed[rel] = key
        scanned_targets[key] = rel
    consumed = {path for path, key in managed.items() if key in ambiguous}
    for key in sorted(ambiguous):
        plan.add('Conflict', key, previous[key]['target'], 'Multiple device files match the saved path. Preserved.')
    seen = set()
    hashes = {}
    streams = {}

    def same_stream(source, candidate):
        pair = (source, candidate)
        if pair not in streams:
            streams[pair] = _same_stream(*pair)
        return streams[pair]

    def sha(entry):
        if entry not in hashes:
            entry.verify()
            progress('Verifying', 0, entry.size, entry.path.name)
            count = 0
            def update(n):
                nonlocal count
                count += n
                progress('Verifying', count, entry.size, entry.path.name)
            hashes[entry] = checksum(entry.path, update)
            entry.verify()
        return hashes[entry]

    deep = options.verification == 'Deep'
    if deep:
        for key in plan.tracks:
            sha(files[key])
        for key in other:
            sha(remote[key])

    def unchanged(row, side, entry, signature):
        # mtime and length alone miss in-place edits with a restored timestamp.
        return (not deep and row.get(side + '_revision') == list(entry.revision)
                and row.get(side + '_stamp') == signature)

    # A missing complete album stays excluded. Interrupted albums have no complete marker.
    albums = defaultdict(list)
    for key, track in plan.tracks.items():
        albums[track.edition].append(key)
    for album, keys in albums.items():
        old = [previous[k] for k in keys if k in previous]
        if (old and all(row.get('complete') and same_edition(row.get('group'), plan.tracks[keys[0]])
                        and row.get('library') == library_key for row in old)
                and not any(by_name.get(folded(row['target'])) for row in old)
                and not any(by_tag.get(plan.tracks[k].slot) or by_tag.get(views[k].slot) for k in keys)):
            plan.missing.add('album:' + album)

    outputs = dict(destinations(views, options))
    wanted = [(key, target, files[key], plan.tracks[key], False) for key, target in outputs.items()]
    if options.external_cover:
        wanted.extend(_cover_jobs(plan, outputs))
    for idx, (key, target, source, track, cover) in enumerate(wanted):
        if key in ambiguous:
            continue
        progress('Comparing', idx + 1, len(wanted), target)
        expected = policy(track, options, cover)
        row = previous.get(key)
        block = {'artist:' + norm(track.credit), 'artist:' + norm(track.on_player.credit),
                 'album:' + track.edition, 'track:' + key}
        excluded = bool(block & (plan.excluded | plan.missing))
        source_sig = fingerprint(source, None if cover else track)
        old = scanned_targets.get(key)
        names = by_name.get(folded(target), [])
        here = old if old in remote else None
        if len(names) > 1 or (names and names[0] != here and
                             (here or names[0] in managed and managed[names[0]] != key)):
            plan.add('Conflict', key, target, 'Destination occupied by another file', track=track)
            consumed.update(names)
            continue
        if names:
            here = names[0]
        # Find a previous layout without trusting filename or tag similarity alone.
        variants = (track, views[key]) if not cover and track.slot != views[key].slot else (track,)
        matches = [] if cover else [p for variant in variants for p in by_tag.get(variant.slot, [])
                                    if p not in consumed and p not in managed and variant.compatible(other[p])]
        if (not here and source.path.suffix.lower() == '.mp3'
                and any(remote[p].path.suffix.lower() in LOSSLESS for p in matches)):
            plan.add('Retained', key, target, 'A possible higher quality copy already exists on the device.',
                     track=track)
            continue
        if not here and matches:
            exact = [p for p in matches if remote[p].size == source.size and sha(remote[p]) == sha(source)]
            if len(exact) == 1:
                here = exact[0]
            elif len(matches) == 1 and row and sha(remote[matches[0]]) == row['sha']:
                here = matches[0]
            elif len(matches) == 1 and same_stream(source, remote[matches[0]]):
                here = matches[0]
            else:
                plan.add('Conflict', key, target, 'Another encode or version exists. Inspect before copying.',
                         source, track=track)
                continue
        if here and here in consumed:
            plan.add('Conflict', key, target, 'Another track claims this file', track=track)
            continue
        existing = remote.get(here)
        if existing:
            consumed.add(here)
            # On a case-insensitive volume both paths may already be the
            # same file. A no-clobber rename onto itself would fail.
            if here != target and folded(here) == folded(target) and (device.root / target).exists():
                if existing.path.samefile(device.root / target):
                    target = here
        seen.add(key)
        off = excluded or (row and not existing and not cover)
        def offer(kind, reason, *, active=True, proof=''):
            if excluded:
                reason = 'Excluded from automatic sync. Select to include once.'
            elif off:
                reason = 'Missing from device. Select to restore.'
            plan.add(kind, key, target, reason, source, existing, track=track, cover=cover,
                     active=active and not off, old_hash=proof)

        if not existing:
            offer('Copy', 'New cover' if cover else 'New track')
            continue
        remote_sig = fingerprint(existing, other.get(here))
        known = row and old == here
        if key in plan.moved_sources and (not known or not row.get('owned')
                or sha(source) != row.get('source_sha') or sha(existing) != row['sha']):
            plan.add('Conflict', key, here, 'Cannot verify both copies after an artist folder change. Preserved.',
                     track=track)
            continue
        intact = known and ((unchanged(row, 'out', existing, remote_sig))
                            or sha(existing) == row['sha'])
        alias = known and row.get('group') != track.edition
        if known and (row.get('library') != library_key or (alias and not (
                same_edition(row.get('group'), track) and sha(source) == row['source_sha']
                and sha(existing) == row['sha']))):
            plan.add('Conflict', key, here, 'This path belonged to another library or edition. Preserved.',
                     track=track)
            continue
        # Compare the actual exported JPEG. Never assume that an existing
        # picture belongs to us, even when adopting an exact match.
        if cover and (not intact or not row.get('owned')):
            try:
                rendered = front_cover(source, options)
            except (ValueError, OSError, MutagenError) as exc:
                plan.add('Conflict', key, here, f'Cannot export cover: {exc}', track=track)
                continue
            if hashlib.sha256(rendered).hexdigest() != sha(existing):
                plan.add('Conflict', key, here, 'Different device cover. Preserved.', track=track)
                continue
            plan.known[key] = dict(target=here, group=track.edition, policy=expected,
                                   library=library_key, source_sha=sha(source), sha=sha(existing),
                                   src_stamp=source_sig, src_revision=list(source.revision),
                                   out_stamp=remote_sig, out_revision=list(existing.revision),
                                   owned=False, complete=False)
            plan.add('Unchanged', key, here, 'Matching cover', track=track)
            continue
        compatible = not cover and here in other and any(t.compatible(other[here]) for t in variants)
        if known and not intact:
            if (here == target and compatible
                    and options.mode != 'Add only'):
                offer('Replace', 'Device copy changed. Select to restore the library version.',
                      active=False, proof=sha(existing))
            else:
                plan.add('Conflict', key, here, 'Device copy changed. Preserved.', track=track)
            continue
        if not intact:
            if source.size != existing.size or sha(existing) != sha(source) or cover:
                if (compatible
                        and options.mode != 'Add only' and same_stream(source, existing)):
                    offer('Replace', 'Same audio with different tags or art. Select to use library copy.',
                          active=False, proof=sha(existing))
                    continue
                plan.add('Conflict', key, here, 'Existing file differs. Preserved.', track=track)
                # A device-side track with different tags may still belong in Inbox.
                if here in other and not compatible:
                    consumed.discard(here)
                continue
            intact = not transform(track, options)
        else:
            intact = (row['policy'] == expected and
                      ((unchanged(row, 'src', source, source_sig)) or sha(source) == row['source_sha']))
        if (known and options.mode != 'Add only' and (not intact or here != target)
                and sha(existing) != row['sha']):
            plan.add('Conflict', key, here, 'Device bytes changed. Preserved.', track=track)
            continue
        if not intact and options.mode != 'Add only':
            offer('Update', 'Refresh library copy or compatibility settings', proof=sha(existing))
        elif here != target and options.mode != 'Add only':
            offer('Move', 'Reorganize verified copy', proof=sha(existing))
        elif intact:
            # Adopt exact copies for change detection. Mirror never owns a pre-existing file.
            plan.known[key] = dict(target=here, group=track.edition, policy=expected, library=library_key,
                                   source_sha=row['source_sha'] if known else sha(source),
                                   sha=row['sha'] if known else sha(existing), src_stamp=source_sig,
                                   src_revision=list(source.revision), out_revision=list(existing.revision),
                                   source_info=track_summary(source, None if cover else track),
                                   device_info=track_summary(existing, other.get(here)),
                                   out_stamp=remote_sig, owned=bool(known and row.get('owned')),
                                   complete=bool(known and row.get('complete')))
            plan.add('Unchanged', key, here, 'Verified' if deep else 'Current', track=track)
        else:
            plan.add('Unchanged', key, here, 'Add only. Existing file retained.', track=track)

    for key, row in previous.items():
        if key in ambiguous:
            continue
        rel = row['target']
        if (key in seen or key in outputs or rel in consumed or rel not in remote):
            continue
        consumed.add(rel)
        entry = remote[rel]
        # Never infer a deletion from a rename or an unselected folder layout.
        if (row.get('owned') and row.get('library') == library_key
                and not key.startswith('@cover/') and options.mode == 'Mirror'
                and sha(entry) == row['sha']
                and rel in other and not local_slots.get(other[rel].slot)
                and row['source_sha'] not in {sha(f) for k, f in files.items()
                                             if f.size == row['src_stamp'][0] and k in plan.tracks}):
            plan.add('Mirror', key, rel, 'Library source removed', existing=entry, track=other[rel],
                     active=True, old_hash=row['sha'])
        else:
            plan.add('Retained', key, rel, 'Previously synced. Retained on device.', track=other.get(rel))

    pending = None
    discovered = set()
    for key, t in other.items():
        if key in consumed or options.discovery == 'Ignore':
            continue
        matches = [x for x in local_slots[t.slot] if x.compatible(t)]
        if matches:
            if not (len(matches) == 1 and t.file.path.suffix.lower() in LOSSLESS
                    and matches[0].file.path.suffix.lower() == '.mp3'):
                plan.add('Conflict', '', key, 'Additional recording or duplicate. Preserved.', track=t)
                continue
            kind = 'Upgrade'
        else:
            kind = 'Inbox'
        if pending is None:
            pending = _pending(plan)
        checksum_key = sha(t.file)
        if checksum_key in discovered or any(sha(e) == checksum_key for e in pending[t.file.size]):
            plan.add('Retained', '', key, 'Already awaiting ingest or identical copy', track=t)
            continue
        discovered.add(checksum_key)
        plan.add(kind, key, key, 'Potential quality upgrade' if matches else 'Device discovery',
                 t.file, track=t, active=options.discovery == 'Copy to Inbox', old_hash=checksum_key)
    device.verify()
    return plan
