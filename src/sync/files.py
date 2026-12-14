"""File boundaries shared by the read-only planner and the transfer worker."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import hashlib
import os
import stat
import unicodedata

from sync.devices import PROTECTED, TRASH, checked, identify, mounts, overlap
import mixie_config as config

CHUNK = 1024 * 1024


def folded(text):
    return unicodedata.normalize('NFC', str(text)).casefold()


def protected(name):
    return folded(name) in PROTECTED or TRASH.fullmatch(name) or name.lower().startswith('.mixie')


def relative(value, *, trash=False, recovery=False):
    value = Path(value)
    if (value.is_absolute() or not value.parts or '..' in value.parts
            or any((folded(p) in PROTECTED or (not trash and protected(p)))
                   and not (recovery and i == 0 and folded(p) == '.rockbox')
                   for i, p in enumerate(value.parts))):
        raise ValueError(f'Unsafe relative path: {value}')
    return value


def stamp(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def checksum(path, progress=None):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(CHUNK):
            h.update(chunk)
            if progress:
                progress(len(chunk))
    return h.hexdigest()


@dataclass(frozen=True)
class Entry:
    path: Path
    revision: tuple

    @property
    def size(self):
        return self.revision[2]

    def verify(self):
        s = self.path.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or stamp(s) != self.revision:
            raise ValueError(f'File changed since preview: {self.path}')


def roots(destination, options):
    paths = config.storage_paths()
    library = checked(paths['music_library'])
    inbox = checked(paths['inbox'], missing=True)
    device = identify(destination)
    path = device.root
    if (path == Path('/') or path == Path.home() or any(protected(p) for p in path.parts)
            or any(overlap(path, p) for p in (config.ROOT, library, inbox))):
        raise ValueError('Choose a separate music folder outside MIXIE, its library and Inbox.')
    trash = None
    if options.trash:
        value = Path(options.trash)
        if (not value.is_absolute() or '..' in value.parts or not TRASH.fullmatch(value.name)
                or any(protected(p) for p in value.parent.parts)
                or value.parent not in (path, path.parent, device.mount)
                or value == device.mount or value.parent in (Path('/'), Path.home())
                or any(overlap(value, p) for p in (config.ROOT, library, inbox))
                or value == path or value in path.parents):
            raise ValueError('Trash must be a dedicated trash folder on the selected storage.')
        if os.path.lexists(value):
            trash = identify(value)
            if (trash.mount != device.mount or trash.session[:2] != device.session[:2]
                    or trash.volume != device.volume):
                raise ValueError('Trash must belong to the same mounted storage.')
    return library, inbox, device, trash


def scan(root, *, trash=False, strict=True):
    """Snapshot file identities. A partial scan is never used to infer removals."""
    if not os.path.lexists(root):
        if strict:
            raise FileNotFoundError(root)
        return {}
    checked(root)
    tree = {}
    dev = root.stat().st_dev
    points = set(mounts())

    def walk(folder):
        for path in sorted(folder.iterdir()):
            if not trash and protected(path.name):
                continue
            s = path.lstat()
            if (path in points or s.st_dev != dev or stat.S_ISLNK(s.st_mode)
                    or (trash and folded(path.name) in PROTECTED)):
                if strict:
                    raise ValueError(f'Link, mount or protected folder in scan: {path}')
                continue
            if stat.S_ISDIR(s.st_mode):
                walk(path)
            elif stat.S_ISREG(s.st_mode) and s.st_nlink == 1:
                tree[str(path.relative_to(root))] = Entry(path, stamp(s))
            elif strict:
                raise ValueError(f'Non-regular or linked file in scan: {path}')
    walk(root)
    return tree


def mount_id(fd):
    with open(f'/proc/self/fdinfo/{fd}', encoding='ascii') as info:
        return next(line.split()[1] for line in info if line.startswith('mnt_id:'))


@contextmanager
def parent_fd(device, rel, *, create=False, trash=False, created=None, recovery=False):
    """Anchor mutations to the approved directory, even if its pathname is reused."""
    rel = relative(rel, trash=trash, recovery=recovery)
    device.verify()
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(device.root, flags)
    try:
        s = os.fstat(fd)
        if (mount_id(fd), s.st_dev, s.st_ino) != device.session:
            raise ValueError('Storage changed.')
        for index, name in enumerate(rel.parts[:-1], 1):
            made = False
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                    made = True
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if mount_id(fd) != device.session[0]:
                raise ValueError('Refusing to cross a mount point.')
            if made and created is not None:
                created[str(Path(*rel.parts[:index]))] = os.fstat(fd).st_ino
        yield fd, rel.name
    finally:
        os.close(fd)


def confirm_entry(fd, name, entry):
    s = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if stamp(s) != entry.revision or s.st_nlink != 1 or not stat.S_ISREG(s.st_mode):
        raise ValueError(f'File changed since preview: {name}')


def remove(device, entry, *, trash=False):
    rel = entry.path.relative_to(device.root)
    with parent_fd(device, rel, trash=trash) as (fd, name):
        confirm_entry(fd, name, entry)
        os.unlink(name, dir_fd=fd)


def empty(device, snapshot, check):
    """Delete only previewed files. A new file or a link aborts cleanup."""
    device.verify()
    if scan(device.root, trash=True) != snapshot:
        raise ValueError('Trash changed. Preview again.')
    folders = []
    for root, dirs, _ in os.walk(device.root, topdown=False, followlinks=False):
        for directory in dirs:
            path = Path(root) / directory
            folders.append((path.relative_to(device.root), path.lstat().st_ino))
    for entry in snapshot.values():
        check()
        remove(device, entry, trash=True)
    for rel, inode in folders:
        check()
        with parent_fd(device, rel, trash=True) as (fd, name):
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(s.st_mode) or s.st_ino != inode:
                raise ValueError('Trash directory changed.')
            os.rmdir(name, dir_fd=fd)
