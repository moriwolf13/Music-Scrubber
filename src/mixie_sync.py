"""Read-only Sync planning. No provider, fingerprint or library write operations."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
import shutil

from mutagen import MutagenError

import constants
import mixie_config as config
from mixie_sync_devices import Device, Options, digest, inventory
from mixie_sync_files import Entry, checksum, folded, relative, roots, scan
from mixie_sync_music import AUDIO, LOSSLESS, Track, destinations, norm, read, transform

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

    @property
    def amount(self):
        if self.kind == 'Trash':
            return int(self.key)
        if self.kind == 'Mirror':
            return self.existing.size
        if self.kind == 'Move' or not self.source:
            return 0
        return self.source.size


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

    def selection(self):
        return {i for i, a in enumerate(self.actions) if a.selected}

    def space(self, selection):
        """Peak extra bytes, including temporary copies before replacement."""
        delta = peak = recovered = incoming = 0
        for i in sorted(selection):
            a = self.actions[i]
            if a.kind in INCOMING:
                incoming += a.amount
            elif a.kind == 'Trash':
                recovered = a.amount
            elif a.kind in ('Copy', 'Replace', 'Update'):
                peak = max(peak, delta + a.amount)
                delta += a.amount
                if a.existing:
                    delta -= a.existing.size
        return peak, max(0, peak + self.minimum - self.free - recovered), incoming

    def add(self, kind, key, target, reason, source=None, existing=None, *,
            track=None, active=False, old_hash='', cover=False):
        track = track or self.tracks.get(key)
        group = track.edition if track else ''
        artist = norm(track.credit) if track else ''
        self.actions.append(Action(kind, key, target, reason, group, artist, source, existing,
                                   active, old_hash, cover))


def library_identity(root):
    s = root.stat()
    return s.st_dev, s.st_ino


def policy(track, options, cover=False):
    if cover:
        return digest(['cover', options.resolution])
    return digest([options.artwork, options.resolution, options.omit_single_disc, track.discs])


def fingerprint(entry, track=None):
    return [entry.size, entry.revision[3], track.metadata if track else '']


def collect(files, plan, progress, local=False):
    items = [(k, v) for k, v in files.items() if v.path.suffix.lower() in AUDIO]
    tracks = {}
    for i, (key, entry) in enumerate(items):
        progress('Reading library' if local else 'Reading device', i + 1, len(items), key)
        try:
            tracks[key] = read(entry)
        except (OSError, MutagenError, ValueError, TypeError, OverflowError) as ex:
            if local:
                raise ValueError(f'Cannot safely inventory library file {key}: {ex}') from ex
            plan.add('Conflict', '', key, f'Unreadable audio: {ex}')
    # Some rips only have a disc number, and disc 1 has no disc total.
    discs = defaultdict(lambda: 1)
    for t in tracks.values():
        discs[t.edition] = max(discs[t.edition], t.discs)
    return {k: replace(t, discs=discs[t.edition]) for k, t in tracks.items()}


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
        for key in keys:
            for name in ('cover.jpg', 'cover.jpeg', 'cover.png', 'folder.jpg', 'front.jpg', 'cover.webp'):
                image = indexed.get(folded(Path(key).parent / name))
                if image:
                    break
            if image:
                break
        if not image:
            key = next((k for k in keys if plan.tracks[k].image_size), None)
            if not key:
                continue
            image = plan.tracks[key].file
        target = str(folder / 'cover.jpg')
        yield '@cover/' + target, target, image, plan.tracks[key]


def _pending(plan):
    index = defaultdict(list)
    for root in (plan.inbox, config.ROOT / constants.staging_folder_name):
        for entry in scan(root, strict=False).values():
            if entry.path.suffix.lower() in AUDIO:
                index[entry.size].append(entry)
    return index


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
    if not plan.tracks:
        raise ValueError('Music Library is empty. Sync cannot proceed.')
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
    for t in plan.tracks.values():
        local_slots[t.slot].append(t)
    previous = prior['files']
    managed = {}
    for key, row in previous.items():
        rel = str(relative(row['target']))
        if rel in managed or not isinstance(row.get('sha'), str) or len(row['sha']) != 64:
            raise ValueError('Duplicate or invalid path in sync inventory.')
        managed[rel] = key
    consumed = set()
    seen = set()
    hashes = {}

    def sha(entry):
        if entry not in hashes:
            entry.verify()
            progress('Verifying', 0, entry.size, entry.path.name)
            hashes[entry] = checksum(entry.path)
            entry.verify()
        return hashes[entry]

    # A missing complete album stays excluded. Interrupted albums have no complete marker.
    albums = defaultdict(list)
    for key, track in plan.tracks.items():
        albums[track.edition].append(key)
    for album, keys in albums.items():
        old = [previous[k] for k in keys if k in previous]
        if (old and all(row.get('complete') and row.get('group') == album for row in old)
                and not any(by_name.get(folded(row['target'])) for row in old)
                and not any(by_tag.get(plan.tracks[k].slot) for k in keys)):
            plan.missing.add('album:' + album)

    outputs = dict(destinations(plan.tracks, options))
    wanted = [(key, target, files[key], plan.tracks[key], False) for key, target in outputs.items()]
    if options.external_cover:
        wanted.extend((*item, True) for item in _album_covers(plan, outputs))
    for idx, (key, target, source, track, cover) in enumerate(wanted):
        progress('Comparing', idx + 1, len(wanted), target)
        expected = policy(track, options, cover)
        row = previous.get(key)
        block = {'artist:' + norm(track.credit), 'album:' + track.edition, 'track:' + key}
        excluded = bool(block & (plan.excluded | plan.missing))
        source_sig = fingerprint(source, None if cover else track)
        old = row and row['target']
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
        matches = [] if cover else [p for p in by_tag.get(track.slot, [])
                                    if p not in consumed and p not in managed and track.compatible(other[p])]
        if not here and matches:
            exact = [p for p in matches if remote[p].size == source.size and sha(remote[p]) == sha(source)]
            if len(exact) == 1:
                here = exact[0]
            elif len(matches) == 1 and row and sha(remote[matches[0]]) == row['sha']:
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
        known = row and row['target'] == here
        intact = known and ((not options.full and row['out_stamp'] == remote_sig)
                            or sha(existing) == row['sha'])
        if known and not intact:
            if not cover and here in other and other[here].compatible(track) and options.mode != 'Add only':
                offer('Replace', 'Device copy changed. Select to restore the library version.',
                      active=False, proof=sha(existing))
            else:
                plan.add('Conflict', key, here, 'Device copy changed. Preserved.', track=track)
            continue
        if not intact:
            if source.size != existing.size or sha(existing) != sha(source) or cover:
                plan.add('Conflict', key, here, 'Existing file differs. Preserved.', track=track)
                # A device-side track with different tags may still belong in Inbox.
                if here in other and not other[here].compatible(track):
                    consumed.discard(here)
                continue
            intact = not transform(track, options)
        else:
            intact = (row['policy'] == expected and
                      ((not options.full and row['src_stamp'] == source_sig) or sha(source) == row['source_sha']))
        if not intact and options.mode != 'Add only':
            if here != target:
                plan.add('Conflict', key, here, 'Change layout and copy options in separate passes.', track=track)
            else:
                offer('Update', 'Refresh library copy or compatibility settings', proof=sha(existing))
        elif here != target and options.mode != 'Add only':
            offer('Move', 'Reorganize verified copy', proof=sha(existing))
        elif intact:
            # Adopt exact copies for change detection. Mirror never owns a pre-existing file.
            plan.known[key] = dict(target=here, group=track.edition, policy=expected,
                                   source_sha=row['source_sha'] if known else sha(source),
                                   sha=row['sha'] if known else sha(existing), src_stamp=source_sig,
                                   out_stamp=remote_sig, owned=bool(known and row.get('owned')),
                                   complete=bool(known and row.get('complete')))
            plan.add('Unchanged', key, here, 'Verified' if options.full else 'Current', track=track)
        else:
            plan.add('Unchanged', key, here, 'Add only. Existing file retained.', track=track)

    for key, row in previous.items():
        rel = row['target']
        if (key in seen or key in outputs or rel in consumed or rel not in remote):
            continue
        consumed.add(rel)
        entry = remote[rel]
        # Never infer a deletion from a rename or an unselected folder layout.
        if (row.get('owned') and not key.startswith('@cover/') and options.mode == 'Mirror'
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
