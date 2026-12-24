"""Apply a selected Sync preview, using the same exclusive session as ingestion."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
import ctypes
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import threading
import uuid

import mixie_config
from sync.credits import lead_artists
from mixie_runlog import save_report
from sync.loudness import Measurements
from sync.planner import DANGER, INCOMING, WRITES, batch_space, fingerprint, library_identity, policy, track_summary
from sync.devices import digest, identify, inventory, write_state
from sync.files import (CHUNK, Entry, checksum, confirm_entry, empty, parent_fd,
                              remove, roots, scan, stamp)
from sync.music import ArtworkError, album_art_cache, front_cover, part, prepare_copy, read, transform


class Cancelled(Exception):
    pass


class Control:
    def __init__(self):
        self.running = threading.Event()
        self.running.set()
        self.cancel = False
        self.after_album = False

    def stop(self, after_album=False):
        self.after_album = after_album
        self.cancel = not after_album
        self.running.set()

    def check(self):
        self.running.wait()
        if self.cancel:
            raise Cancelled()


@dataclass
class Report:
    done: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    discovered: dict = field(default_factory=dict)
    cancelled: bool = False
    written: int = 0
    recovered: int = 0
    free: int | None = None
    backup: str = ""
    conflicts: int = 0
    warnings: list = field(default_factory=list)

    def text(self):
        return '\n'.join([
            'Stopped' if self.cancelled else ('Finished with errors' if self.errors else
            'Completed with warnings' if self.conflicts or self.warnings else 'Finished'),
            f'{len(self.done)} operations completed, {len(self.errors)} failed',
            f'{self.written:,} bytes written, {self.recovered:,} bytes removed',
            f'{sum(len(a) for a in self.discovered.values())} tracks copied to Inbox',
            f'{self.free:,} bytes free' if self.free is not None else 'Device unavailable',
            f'{self.conflicts} conflicts preserved',
            *([self.backup] if self.backup else []),
            *['Warning   ' + text for text in self.warnings],
            *['Failed   ' + text for text in self.errors], *self.done])


def require_space(root, minimum, required):
    if shutil.disk_usage(root).free < minimum + required:
        raise ValueError('Insufficient space for the transfer and free-space reserve.')


def _publish(src, name, dst, target):
    """Linux no-clobber rename, including FAT filesystems without hard links."""
    fn = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if fn is None:
        raise OSError('This system does not support safe no-clobber rename.')
    if fn(src, os.fsencode(name), dst, os.fsencode(target), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def _verified_old(a):
    a.existing.verify()
    if not a.old_hash or checksum(a.existing.path) != a.old_hash:
        raise ValueError('The previous device file changed.')
    a.existing.verify()


def _prune(device, source, created):
    # Only an empty directory that MIXIE itself created may be removed.
    for folder in source.path.relative_to(device.root).parents:
        if str(folder) not in created:
            continue
        try:
            with parent_fd(device, folder) as (fd, name):
                if os.stat(name, dir_fd=fd, follow_symlinks=False).st_ino != created[str(folder)]:
                    break
                os.rmdir(name, dir_fd=fd)
                del created[str(folder)]
        except OSError:
            break


def _move(device, a, created):
    _verified_old(a)
    with parent_fd(device, a.existing.path.relative_to(device.root)) as (old_fd, old_name):
        with parent_fd(device, a.target, create=True, created=created) as (fd, name):
            confirm_entry(old_fd, old_name, a.existing)
            _publish(old_fd, old_name, fd, name)
    if checksum(device.root / a.target) != a.old_hash:
        raise ValueError('Moved copy failed verification.')
    return a.old_hash


@contextmanager
def prepared(plan, action, gains, control, progress):
    src = action.source
    src.verify()
    if action.kind in INCOMING or action.kind == 'Move':
        yield src.path
    elif action.cover or transform(plan.tracks[action.key], plan.options):
        with tempfile.TemporaryDirectory(prefix='mixie-export-') as folder:
            path = Path(folder) / Path(action.target).name
            if action.cover:
                path.write_bytes(front_cover(src, plan.options))
            else:
                shutil.copyfile(src.path, path)
                gain = None
                if plan.options.replaygain:
                    gain = gains.tags(path, checksum(path), control, progress)
                prepare_copy(path, plan.tracks[action.key], plan.options, gain)
            src.verify()
            yield path
    else:
        yield src.path


def transfer(device, target, source, a, minimum, control, progress, created=None):
    """Write a unique sibling, flush and reread it before publishing."""
    size = source.stat().st_size
    require_space(device.root, minimum, size)
    with parent_fd(device, target, create=True, created=created) as (fd, name):
        tmp = '.mixie-copy-' + uuid.uuid4().hex + '.tmp'
        writer = os.open(tmp, os.O_EXCL | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            h = hashlib.sha256()
            count = 0
            with os.fdopen(writer, 'wb') as out, source.open('rb') as src:
                while data := src.read(CHUNK):
                    control.check()
                    if count % (32 * CHUNK) == 0:
                        device.verify()
                        require_space(device.root, minimum, size - count)
                    h.update(data)
                    out.write(data)
                    count += len(data)
                    progress('Copying', count, size, target)
                out.flush()
                os.fsync(out.fileno())
                expected = os.fstat(out.fileno())
            if count != size:
                raise ValueError('Source length changed.')
            actual = hashlib.sha256()
            reader = os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            with os.fdopen(reader, 'rb') as check:
                if os.fstat(reader).st_ino != expected.st_ino:
                    raise ValueError('Temporary copy was replaced.')
                while data := check.read(CHUNK):
                    control.check()
                    actual.update(data)
                    progress('Verifying', check.tell(), size, target)
            if h.digest() != actual.digest() or (a.kind in INCOMING and h.hexdigest() != a.old_hash):
                raise ValueError('Read-back checksum failed.')
            a.source.verify()
            device.verify()
            control.check()
            require_space(device.root, minimum, 0)
            if stamp(os.stat(tmp, dir_fd=fd, follow_symlinks=False)) != stamp(expected):
                raise ValueError('Temporary file changed during verification.')
            if a.existing:
                _verified_old(a)
            if a.existing and a.existing.path == device.root / target:
                confirm_entry(fd, name, a.existing)
                os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                _publish(fd, tmp, fd, name)
                if a.existing:
                    # A single settings change may affect both layout and artwork.
                    device.verify()
                    if checksum(device.root / target) != h.hexdigest():
                        raise ValueError('New destination failed verification. Old file retained.')
                    _verified_old(a)
                    remove(device, a.existing)
            return h.hexdigest(), size
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass


def _record(plan, action, out_hash, source_hash):
    path = plan.device.root / action.target
    entry = Entry(path, stamp(path.lstat()))
    entry.verify()
    track = None if action.cover else plan.tracks[action.key]
    old = plan.prior['files'].get(plan.moved_sources.get(action.key, action.key), {})
    # Adopting or moving a user's own file never gives Mirror delete authority.
    owned = action.kind == 'Copy' or bool(old.get('owned'))
    # A direct copy has already passed a full byte readback. Its tags and
    # pictures are identical to the input, including for large embedded art.
    output = track
    if track and (action.kind == 'Move' or transform(track, plan.options)):
        output = read(entry)
        entry.verify()
    return dict(target=action.target, group=action.group, owned=owned, complete=False,
                library=plan.library_key,
                src_stamp=fingerprint(action.source, track), source_sha=source_hash,
                src_revision=list(action.source.revision), out_revision=list(entry.revision),
                source_info=track_summary(action.source, track), device_info=track_summary(entry, output),
                out_stamp=fingerprint(entry, output),
                sha=out_hash, policy=policy(track, plan.options, action.cover))


def _validate(plan, indices, confirmed):
    if not indices <= {i for i, a in enumerate(plan.actions) if a.kind in WRITES}:
        raise ValueError('Unknown or unavailable operation.')
    if not confirmed and any(plan.actions[i].kind in DANGER for i in indices):
        raise ValueError('Confirm replacements or permanent removals first.')
    if roots(plan.device.root, plan.options) != (plan.library, plan.inbox, plan.device, plan.trash):
        raise ValueError('Storage settings changed. Preview again.')
    if inventory(plan.device) != plan.prior:
        raise ValueError('Another sync ran. Preview again.')
    if (plan.options.featured_titles and
            lead_artists(plan.library, plan.options.featured_leads) != plan.artist_groups):
        raise ValueError('Artist grouping changed. Preview again.')
    if (library_identity(plan.library) != plan.library_id or scan(plan.library) != plan.files
            or scan(plan.device.root) != plan.remote):
        raise ValueError('Music changed since preview. Refresh before continuing.')
    _, deficit, incoming = plan.space(indices)
    if deficit:
        raise ValueError('Reduce the selection to keep the free-space reserve.')
    if incoming:
        require_space(plan.inbox if plan.inbox.exists() else plan.inbox.parent, 0, incoming)


def apply(plan, selection=None, *, confirmed=False, exclusions=None, control=None,
          progress=lambda *_: None):
    """Use only indices from the in-memory plan. Never replay persisted operations."""
    import mixie
    control = control or Control()
    indices = set(plan.selection() if selection is None else selection)
    result = Report(conflicts=sum(a.kind == 'Conflict' for a in plan.actions),
                    warnings=list(plan.warnings))
    try:
        with mixie.ingest_session():
            _validate(plan, indices, confirmed)
            _apply(plan, indices, exclusions, control, progress, result)
    except Exception as error:
        result.errors.append(f'Sync stopped · {type(error).__name__} · {error}')
        raise
    finally:
        if not save_report(mixie_config.ROOT, 'sync', report_lines(plan, indices, result)):
            result.warnings.append('Could not save Sync history. Copy this report before closing.')
    return result


def report_lines(plan, indices, result):
    """Record what was selected separately from what actually finished."""
    opts = plan.options
    yield f'{opts.mode} · filenames {opts.filename} · verification {opts.verification}'
    skipped = sum(a.kind in WRITES and i not in indices for i, a in enumerate(plan.actions))
    yield f'{len(indices)} selected, {skipped} skipped of {len(plan.actions)} preview rows'
    yield result.text()
    yield 'Preview decisions'
    for index, action in enumerate(plan.actions):
        decision = ('Selected' if index in indices else 'Skipped') if action.kind in WRITES else 'Kept'
        target = action.target
        if action.kind in ('Move', 'Update') and action.existing:
            old = action.existing.path.relative_to(plan.device.root).as_posix()
            if old != target:
                target = f'{old} → {target}'
        yield f'{decision} · {action.kind} · {target} · {action.reason}'


def _apply(plan, indices, exclusions, control, progress, report):
    created = dict(plan.prior.get('created', {}))
    gains = Measurements()
    device = plan.device
    opts = plan.options
    if opts.device_backup == 'Automatic':
        from sync.snapshots import backup
        report.backup = backup(device, opts, control.check, progress)
        _validate(plan, indices, True)
    state = dict(plan.prior['files'])
    state.update(plan.known)
    for key in plan.known.keys() & plan.moved_sources.keys():
        del state[plan.moved_sources[key]]
    blocked = plan.excluded | plan.missing if exclusions is None else set(exclusions)
    by_album = defaultdict(list)
    for i in sorted(indices):
        a = plan.actions[i]
        if a.kind == 'Trash':
            control.check()
            empty(plan.trash, plan.trash_files, control.check)
            report.done.append('Emptied   ' + a.target)
            report.recovered += a.amount
        else:
            by_album[a.group].append(a)
    peak, _, incoming = plan.space(indices)
    if peak:
        require_space(device.root, plan.minimum, peak)
    if incoming:
        plan.inbox.mkdir(exist_ok=True)
        inbox = identify(plan.inbox)
    total = sum(map(len, by_album.values()))
    done = 0

    def persist():
        if (by_album or state != plan.prior['files'] or sorted(blocked) != plan.prior['excluded']):
            write_state(device.key + '.json', dict(files=state, excluded=sorted(blocked), created=created))

    expected = defaultdict(set)
    for key, track in plan.tracks.items():
        expected[track.edition].add(key)
    verified = set(plan.known)
    for group, actions in by_album.items():
        batch = 'Sync-' + uuid.uuid4().hex
        stop = False
        batch_start = done
        try:
            # Recheck each album before the first write, including after a pause.
            control.check()
            device.verify()
            estimate = batch_space(actions)
            if estimate:
                require_space(device.root, plan.minimum, estimate)
            with album_art_cache():
                for a in actions:
                    control.check()
                    device.verify()
                    progress('Batch', done, total, a.target)
                    if a.kind == 'Mirror':
                        if (opts.mode != 'Mirror' or not state[a.key]['owned']
                                or state[a.key].get('library') != plan.library_key
                                or library_identity(plan.library) != plan.library_id
                                or scan(plan.library) != plan.files):
                            raise ValueError('The library or mirror selection changed.')
                        _verified_old(a)
                        remove(device, a.existing)
                        del state[a.key]
                        report.recovered += a.amount
                    elif a.kind in INCOMING:
                        name = digest(a.key)[:10] + ' - ' + part(Path(a.key).stem) + Path(a.key).suffix.lower()
                        target = str(Path(batch) / name)
                        sig, n = transfer(inbox, target, a.source.path, a, 0, control, progress)
                        report.written += n
                        report.discovered.setdefault(batch, {})[name] = sig
                    else:
                        progress('Preparing', 0, 1, a.target)
                        a.source.verify()
                        if a.kind == 'Move':
                            out_hash = _move(device, a, created)
                            prior_key = plan.moved_sources.get(a.key, a.key)
                            source_hash = plan.prior['files'].get(prior_key, {}).get('source_sha', out_hash)
                        else:
                            with prepared(plan, a, gains, control, progress) as path:
                                out_hash, n = transfer(device, a.target, path, a, plan.minimum, control, progress, created)
                                report.written += n
                                source_hash = out_hash if path == a.source.path else checksum(a.source.path)
                        a.source.verify()
                        state[a.key] = _record(plan, a, out_hash, source_hash)
                        if a.key in plan.moved_sources:
                            del state[plan.moved_sources[a.key]]
                        verified.add(a.key)
                        if a.existing and a.existing.path != device.root / a.target:
                            _prune(device, a.existing, created)
                    done += 1
                    report.done.append(a.kind + '   ' + a.target)
                    progress('Batch', done, total, a.target)
            if expected[group] <= verified:
                for key in expected[group]:
                    state[key] = dict(state[key], complete=True)
        except Cancelled:
            report.cancelled = True
        except ArtworkError as exc:
            report.errors.append(f'{a.target} · {exc} · remaining album files deferred')
            done = batch_start + len(actions)
            progress('Batch', done, total, f'Artwork deferred · {a.target}')
        except Exception as exc:
            stop = True
            report.errors.append(f'{group} · {exc}')
        persist()
        if control.after_album and done < total:
            report.cancelled = True
        if report.cancelled or stop:
            break
    if not by_album:
        persist()
    gains.save()
    try:
        device.verify()
        report.free = shutil.disk_usage(device.root).free
    except (OSError, ValueError):
        report.errors.append('Storage disconnected. Reconnect and preview to continue.')
