"""Optional snapshots of a selected card folder, independent of music Sync."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
import uuid
import zipfile

import archive
from backups import library
import mixie_archive_layout as layout
import mixie_config as config
import sort
from sync.devices import Device, identify, mounts, overlap
from sync.files import CHUNK, Entry, confirm_entry, folded, parent_fd, protected, relative, stamp
from sync.music import AUDIO


MANIFEST = 'mixie-device.json'
MUSIC = AUDIO | {'.aac', '.alac', '.ogg', '.m4a', '.opus', '.wma', '.ape', '.wv', '.dsf', '.mpc'}
JUNK = {'thumbs.db', '.ds_store', 'desktop.ini', '.cache', 'lost+found', '.fseventsd'}


def destination(folder):
    """Replacement cards need no previous pairing. Never restore into MIXIE."""
    device = identify(folder)
    root = device.root
    paths = config.storage_paths()
    if (root == Path('/') or root == Path.home() or any(protected(x) for x in root.parts)
            or any(overlap(root, x) for x in (config.ROOT, paths['music_library'], paths['inbox']))):
        raise ValueError('Choose a separate device folder outside your library and MIXIE.')
    return device


def safe_name(value):
    if (not isinstance(value, str) or '\\' in value or ':' in value
            or any(ord(c) < 32 for c in value) or value != str(Path(value))
            or value == MANIFEST):
        raise ValueError(f'Unsafe device backup name: {value!r}')
    return relative(value, recovery=True)


def rules(text):
    return tuple(safe_name(s.strip().rstrip('/')) for s in text.splitlines() if s.strip())


def source(music, options):
    if options.device_backup == 'Disabled' or not options.backup_root:
        raise ValueError('Enable backups and explicitly choose a backup folder on this device.')
    root = destination(options.backup_root)
    music.verify()
    if (root.session[:2] != music.session[:2] or root.volume != music.volume
            or not music.root.is_relative_to(root.root)):
        raise ValueError('Choose the card folder containing the selected Music folder.')
    rules(options.backup_include)
    rules(options.backup_exclude)
    return root


def ignored(name, music):
    path = Path(name)
    if any(folded(k) in JUNK for k in path.parts) or path.suffix.lower() in {'.tmp', '.part'}:
        return True
    # Keep Rockbox voice prompts, themes and icons. A music file stays
    # outside the snapshot even when someone placed it under .rockbox.
    if path.suffix.lower() in MUSIC:
        return True
    return (folded(path.parts[0]) != '.rockbox' and path.is_relative_to(music)
            and folded(path.name) == 'cover.jpg')


def inventory(device, music, options, check):
    include, exclude = rules(options.backup_include), rules(options.backup_exclude)
    mp = music.root.relative_to(device.root)
    nested = set(mounts()) - {device.root}
    result = {}
    def walk(folder):
        for path in sorted(folder.iterdir()):
            check()
            rel = path.relative_to(device.root)
            if include and not any(overlap(rel, key) for key in include):
                continue
            if any(rel.is_relative_to(key) for key in exclude):
                continue
            if protected(path.name) and folded(str(rel)) != '.rockbox':
                continue
            if ignored(rel, mp):
                continue
            safe_name(str(rel))
            s = path.lstat()
            if path in nested or s.st_dev != device.session[1] or stat.S_ISLNK(s.st_mode):
                raise ValueError(f'Unsafe link or nested mount: {rel}')
            if stat.S_ISDIR(s.st_mode):
                walk(path)
            elif stat.S_ISREG(s.st_mode) and s.st_nlink == 1:
                result[str(rel)] = Entry(path, stamp(s))
            else:
                raise ValueError(f'Unsupported file on card: {rel}')
    device.verify()
    walk(device.root)
    device.verify()
    return result


@contextmanager
def open_entry(device, entry):
    with parent_fd(device, entry.path.relative_to(device.root), recovery=True) as (fd, leaf):
        confirm_entry(fd, leaf, entry)
        with os.fdopen(os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), 'rb') as stream:
            if stamp(os.fstat(stream.fileno())) != entry.revision:
                raise ValueError('Card changed during backup.')
            yield stream
            confirm_entry(fd, leaf, entry)


def stream_hash(stream, check, out=None):
    sha = hashlib.sha256()
    while chunk := stream.read(CHUNK):
        check()
        sha.update(chunk)
        if out is not None:
            out.write(chunk)
    return sha.hexdigest()


def store():
    return layout.directory(Path(archive.backup_folder) / 'Devices')


def history(key):
    if not re.fullmatch('[a-f0-9]{64}', key):
        raise ValueError('Invalid card identifier.')
    folder = layout.directory(store() / key)
    return sorted((p for p in folder.glob('*.zip') if re.fullmatch(r'\d{19}-[0-9a-f]{12}\.zip', p.name)),
                  reverse=True)


def inspect(path, check=lambda: None, progress=lambda *_: None):
    if path.parent.parent != store() or path not in history(path.parent.name):
        raise ValueError('Choose a MIXIE device backup.')
    before = library._stamp(path)
    with zipfile.ZipFile(path) as saved:
        if saved.getinfo(MANIFEST).file_size > 32 * 1024**2:
            raise ValueError('Invalid device manifest.')
        info = json.loads(saved.read(MANIFEST))
        files = info.get('files')
        if info['music'] != '.':
            safe_name(info['music'])
        if (info.get('version') != 1 or info.get('device') != path.parent.name
                or not isinstance(files, dict) or not files or not isinstance(info.get('music'), str)
                or len(saved.infolist()) != len(files)+1
                or set(saved.namelist()) != set(files) | {MANIFEST}
                or len({folded(k) for k in files}) != len(files)):
            raise ValueError('Invalid or ambiguous snapshot.')
        for i, (name, sha) in enumerate(files.items(), 1):
            rel = safe_name(name)
            member = saved.getinfo(name)
            if (ignored(rel, info['music']) or member.is_dir()
                    or stat.S_ISLNK(member.external_attr >> 16)):
                raise ValueError('Unexpected backup member.')
            progress('Checking snapshot', i, len(files), name)
            with saved.open(member) as stream:
                if stream_hash(stream, check) != sha:
                    raise ValueError(f'Backup verification failed for {name}.')
    if before != library._stamp(path):
        raise ValueError('Snapshot changed during verification.')
    return info


def backup(music, options, check=lambda: None, progress=lambda *_: None):
    device = source(music, options)
    entries = inventory(device, music, options, check)
    previous = history(music.key)
    last = inspect(previous[0], check, progress) if previous else None
    if not entries:
        if last:
            raise ValueError('Card appears empty. Prior backups protected. Check the card and selection.')
        return 'No device files selected. No snapshot created.'
    hashes = {}
    for i, (name, entry) in enumerate(entries.items(), 1):
        progress('Reading device', i, len(entries), name)
        with open_entry(device, entry) as original:
            hashes[name] = stream_hash(original, check)
    if last:
        old = last['files']
        if hashes == old:
            if inventory(device, music, options, check) != entries:
                raise ValueError('Card changed during comparison.')
            return 'Device backup verified. No changes.'
        if len(old.keys() - hashes.keys()) > len(old) / 4:
            raise ValueError('Over 25% of backed-up files disappeared. Check this card or selection. Backups protected.')
    folder = layout.directory(store() / music.key, create=True)
    library.require_space(folder, sum(e.size for e in entries.values()) + len(json.dumps(hashes)), len(entries))
    when = time.time_ns()
    target = folder / f'{when}-{uuid.uuid4().hex[:12]}.zip'
    if previous and target.name <= previous[0].name:
        raise ValueError('Check the clock before rotating device backups.')
    info = dict(version=1, device=music.key, music=str(music.root.relative_to(device.root)),
                created=when, files=hashes)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.new-')
    try:
        with os.fdopen(fd, 'wb') as out:
            with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as saved:
                saved.writestr(MANIFEST, json.dumps(info, sort_keys=True))
                for i, (name, entry) in enumerate(entries.items(), 1):
                    progress('Backing up device', i, len(entries), name)
                    with open_entry(device, entry) as original, saved.open(name, 'w', force_zip64=True) as dest:
                        if stream_hash(original, check, dest) != hashes[name]:
                            raise ValueError('Device contents changed during backup.')
            out.flush()
            os.fsync(out.fileno())
        if inventory(device, music, options, check) != entries:
            raise ValueError('Card changed during backup. Retry.')
        check()
        layout.rename_noreplace(Path(tmp), target)
        sort._sync_directory(folder)
        try:
            if inspect(target, check, progress) != info:
                raise ValueError('The new backup did not verify.')
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    finally:
        Path(tmp).unlink(missing_ok=True)
    # The previous verified copy always survives a rotation. Never remove an
    # unrecognized, corrupt or changed archive to make room.
    for old in previous[options.backup_keep-1:]:
        before = library._stamp(old)
        inspect(old, check, progress)
        check()
        if before == library._stamp(old):
            old.unlink()
            sort._sync_directory(folder)
    return f'Backed up and verified {len(entries)} device files in {target.name}.'


@dataclass(frozen=True)
class Restore:
    archive: Path
    revision: tuple
    device: Device
    info: dict
    existing: dict
    sizes: dict


def existing(device, name):
    try:
        with parent_fd(device, name, recovery=True) as (fd, leaf):
            s = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
                raise ValueError(f'Unsafe destination for {name}')
            return Entry(device.root / name, stamp(s))
    except FileNotFoundError:
        return None


def preview_restore(path, device, check=lambda: None, progress=lambda *_: None):
    device.verify()
    if destination(device.root) != device:
        raise ValueError('Recheck the destination card.')
    revision = library._stamp(path)
    info = inspect(path, check, progress)
    with zipfile.ZipFile(path) as saved:
        sizes = {name: saved.getinfo(name).file_size for name in info['files']}
    present = {}
    for name in sizes:
        check()
        present[name] = existing(device, name)
    if revision != library._stamp(path):
        raise ValueError('Backup changed. Preview again.')
    return Restore(path, revision, device, info, present, sizes)


def restore(plan, names, *, confirmed=False, replace=False, check=lambda: None, progress=lambda *_: None):
    from sync.transfer import _publish
    device = plan.device
    names = set(names)
    if not confirmed or not names or not names <= plan.sizes.keys():
        raise ValueError('Select files and confirm the destination first.')
    if (destination(device.root) != device or library._stamp(plan.archive) != plan.revision
            or inspect(plan.archive, check, progress) != plan.info):
        raise ValueError('Backup or destination changed. Preview again.')
    for name in names:
        if existing(device, name) != plan.existing[name]:
            raise ValueError('Files changed. Preview again.')
        if plan.existing[name] and not replace:
            raise ValueError('Confirm overwriting the selected existing files.')
    if sum(plan.sizes[n] for n in names) > shutil.disk_usage(device.root).free:
        raise ValueError('Not enough space to restore these files.')
    with zipfile.ZipFile(plan.archive) as saved:
        for index, name in enumerate(sorted(names), 1):
            progress('Restoring device', index, len(names), name)
            entry = plan.existing[name]
            digest = plan.info['files'][name]
            with parent_fd(device, name, recovery=True, create=True) as (fd, leaf):
                tmp = '.mixie-restore-' + uuid.uuid4().hex
                writer = os.open(tmp, os.O_EXCL | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                try:
                    with os.fdopen(writer, 'wb') as out, saved.open(name) as src:
                        if stream_hash(src, check, out) != digest:
                            raise ValueError('Archive changed during restore.')
                        out.flush()
                        os.fsync(writer)
                        before = stamp(os.fstat(writer))
                    with os.fdopen(os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), 'rb') as stream:
                        if stream_hash(stream, check) != digest:
                            raise ValueError('Device readback failed.')
                    check()
                    device.verify()
                    if before != stamp(os.stat(tmp, dir_fd=fd, follow_symlinks=False)):
                        raise ValueError('Temporary file changed during restore.')
                    if entry:
                        confirm_entry(fd, leaf, entry)
                        os.replace(tmp, leaf, src_dir_fd=fd, dst_dir_fd=fd)
                    else:
                        _publish(fd, tmp, fd, leaf)
                    os.fsync(fd)
                finally:
                    try:
                        os.unlink(tmp, dir_fd=fd)
                    except FileNotFoundError:
                        pass
    return f'Restored {len(names)} verified files. Select the music folder and preview Sync to refill the card.'
