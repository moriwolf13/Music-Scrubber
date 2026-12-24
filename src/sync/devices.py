"""Mounted storage identity, per-device preferences and verified Sync inventories."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

import mixie_config as config

VERIFICATION = ('Quick', 'Standard', 'Deep')
MODES = ('Update', 'Add only', 'Mirror')
LEVELS = ('Album artist', 'Track artist', 'Album', 'Genre', 'Year', 'None')
# These are ordinary profile fields. Keep the player's compatibility,
# discovery, backup and free-space settings when changing the layout.
MUSIC_AND_COVER = dict(folders=('Album',), album_format='Album', discs='Combined',
                       filename='title', external_cover=True, mode='Update', empty_trash=False)
TRASH = re.compile(r'(?i)\.?(?:trash|trashes|trash-\d+)')
PROTECTED = {'.rockbox', 'system volume information', '$recycle.bin', 'lost+found',
             'android', 'firmware', '.android_secure', '.spotlight-v100', '.fseventsd'}
GIB = 1024 ** 3


BACKUP_FIELDS = dict(device_backup='Disabled', backup_root='', backup_include='',
                     backup_exclude='', backup_keep=2)


@dataclass(frozen=True)
class Options:
    mode: str = 'Update'
    folders: tuple = ('Album artist', 'Album')
    album_format: str = 'Album'
    filename: str = 'title'
    filename_artist: str = 'Track artist'
    discs: str = 'Automatic'
    artwork: str = 'Original'
    resolution: int = 0
    external_cover: bool = False
    omit_single_disc: bool = True
    reserve: float = 2
    unit: str = 'GiB'
    full: bool = False  # Compatibility with the original profile format.
    verification: str = 'Standard'
    replaygain: bool = False
    device_backup: str = 'Disabled'
    backup_root: str = ''
    backup_include: str = ''
    backup_exclude: str = ''
    backup_keep: int = 2
    discovery: str = 'Copy to Inbox'
    trash: str = ''
    empty_trash: bool = False
    featured_titles: bool = False
    featured_leads: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'folders', tuple(self.folders))
        if self.full:
            object.__setattr__(self, 'verification', 'Deep')
        if (self.device_backup not in ('Disabled', 'Manual', 'Automatic')
                or type(self.backup_keep) is not int or not 2 <= self.backup_keep <= 20
                or not all(isinstance(v, str) for v in
                           (self.backup_root, self.backup_include, self.backup_exclude))
                or self.verification not in VERIFICATION or self.mode not in MODES or self.filename not in config.FILENAME_FORMATS
                or not 1 <= len(self.folders) <= 5 or set(self.folders) - set(LEVELS)
                or self.album_format not in ('Album', 'Artist - Album', 'Year - Album')
                or self.filename_artist not in LEVELS[:2]
                or self.discs not in ('Automatic', 'Separate', 'Combined')
                or self.artwork not in ('Original', 'JPEG', 'PNG', 'Remove')
                or self.resolution not in (0, 300, 600, 800, 1200)
                or self.discovery not in ('Copy to Inbox', 'Ask', 'Ignore')
                or self.unit not in ('MiB', 'GiB', '%')
                or not 0 < self.reserve < (100 if self.unit == '%' else 1000000)
                or not isinstance(self.trash, str) or not isinstance(self.featured_leads, str)
                or any(type(getattr(self, key)) is not bool for key in
                       ('replaygain', 'external_cover', 'omit_single_disc', 'full', 'empty_trash',
                        'featured_titles'))):
            raise ValueError('Invalid sync options or free-space reserve.')

    def minimum(self, total):
        factor = {'MiB': 2**20, 'GiB': GIB, '%': total / 100}[self.unit]
        return max(1, int(self.reserve * factor))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def overlap(a, b):
    return a == b or a in b.parents or b in a.parents


def checked(path, *, missing=False):
    """Do not resolve or silently substitute a missing mount."""
    value = Path(path).expanduser()
    if not value.is_absolute() or '..' in value.parts:
        raise ValueError('Choose an absolute, mounted folder.')
    for folder in (*reversed(value.parents), value):
        try:
            mode = folder.lstat().st_mode
        except FileNotFoundError:
            if missing and folder == value:
                return value
            raise
        if not stat.S_ISDIR(mode):
            raise ValueError(f'Expected a directory without links: {folder}')
    return value


def _unescape(text):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), text)


def mounts():
    """Use kernel mount IDs for this session, filesystem UUIDs across sessions."""
    result = {}
    with open('/proc/self/mountinfo', encoding='utf-8', errors='replace') as source:
        for line in source:
            before, after = line.split(' - ', 1)
            parts = before.split()
            result[Path(_unescape(parts[4]))] = (parts[0], parts[2], _unescape(after.split()[1]))
    return result


@dataclass(frozen=True)
class Device:
    root: Path
    mount: Path
    session: tuple
    volume: str
    player: str
    block: str

    @property
    def key(self):
        # A replacement ordinary folder must not inherit earlier delete authority.
        local_id = self.session[2] if self.mount == Path('/') else None
        return digest([self.volume, self.root.relative_to(self.mount), local_id])

    def verify(self):
        if identify(self.root) != self:
            raise ValueError('The device or folder changed. Reconnect and preview again.')


def identify(path, table=None):
    path = checked(path)
    table = mounts() if table is None else table
    mount = next(p for p in (path, *path.parents) if p in table)
    mid, dev, block = table[mount]
    data = {}
    try:
        for line in Path('/run/udev/data/b' + dev).read_text().splitlines():
            if line.startswith('E:') and '=' in line:
                key, val = line[2:].split('=', 1)
                data[key] = val
    except (OSError, UnicodeError):
        pass
    info = path.stat()
    player = data.get('ID_SERIAL', '')
    volume = data.get('ID_FS_UUID')
    if not volume:
        # An ordinary folder is tied to its location and directory identity.
        # Never identify a different removable card by its mount name alone.
        mtp = next((part for part in path.relative_to(mount).parts if part.startswith('mtp:')), '')
        volume = digest([mount, info.st_dev, player, mid if mount != Path('/') else '', mtp])
    return Device(path, mount, (mid, info.st_dev, info.st_ino), volume, player, block)


def removable():
    table = mounts()
    roots = [Path('/media'), Path('/run/media'), Path(f'/run/user/{os.getuid()}/gvfs')]
    candidates = [p for p in table if any(r in p.parents for r in roots)]
    gvfs = roots[-1]
    if gvfs in table:
        try:
            candidates += list(gvfs.glob('mtp:*'))
        except OSError:
            pass
    devices = []
    for path in candidates:
        try:
            devices.append(identify(path, table))
        except (ValueError, OSError):
            continue
    return devices


def eject(device):
    import subprocess
    device.verify()
    if not device.block.startswith('/dev/') or device.mount not in [d.mount for d in removable()]:
        raise ValueError('Use the system file manager to eject this storage.')
    # Unmount just this partition. Other slots on a shared reader stay online.
    result = subprocess.run(['udisksctl', 'unmount', '--no-user-interaction', '-b', device.block],
                            capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'Unmount failed.')


def read_state(name, default):
    directory = checked(config.ROOT / '.mixie-sync', missing=True)
    path = directory / name
    if not os.path.lexists(path):
        return default
    config._safe_record(path)
    if path.stat().st_size > 256 * 1024 * 1024:
        raise ValueError('Sync inventory is too large.')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('version') != 1:
        raise ValueError('Unknown sync settings or inventory version.')
    return data


def write_state(name, value):
    directory = checked(config.ROOT / '.mixie-sync', missing=True)
    directory.mkdir(exist_ok=True, mode=0o700)
    target = directory / name
    config._safe_record(target)
    fd, tmp = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(dict(value, version=1), stream, sort_keys=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def preferences():
    data = read_state('profiles.json', {'version': 1, 'profiles': {}, 'defaults': {},
                                        'ignored': [], 'busy': 'Ask', 'detect': True})
    if (data['busy'] not in ('Ask', 'Queue', 'Block') or not isinstance(data['profiles'], dict)
            or not isinstance(data['ignored'], list)):
        raise ValueError('Invalid Sync preferences.')
    return data


def profile_options(data, name=''):
    values = {}
    for settings in (data['defaults'], data['profiles'].get(name, {}).get('overrides', {})):
        layer = dict(settings)
        if 'full' in layer:
            legacy = layer.pop('full')
            layer.setdefault('verification', 'Deep' if legacy else 'Standard')
        values.update(layer)
    # A global preference must never expand the scan beyond the Music folder.
    return Options(**{**values, **BACKUP_FIELDS})


def card_backup(card, mount):
    fields = {k: card.get(k, default) for k, default in BACKUP_FIELDS.items()}
    if fields['backup_root']:
        fields['backup_root'] = str(mount / Path(fields['backup_root']).relative_to(card['mount']))
    return fields


def remember(data, name, device, options):
    """Keep an association for each card. The reader can change independently."""
    base = profile_options(data)
    values = {k: v for k, v in asdict(options).items() if v != getattr(base, k)}
    item = data['profiles'].setdefault(name, {'cards': {}})
    item['overrides'] = values
    # Trash approval belongs to this volume and folder alone.
    for k in ('trash', 'empty_trash', *BACKUP_FIELDS):
        values.pop(k, None)
    item['cards'][device.volume] = dict(device_key=device.key, folder=str(device.root.relative_to(device.mount)),
                                        mount=str(device.mount), player=device.player,
                                        trash=options.trash, empty_trash=options.empty_trash)
    item['cards'][device.volume].update({k: getattr(options, k) for k in BACKUP_FIELDS})
    item['last'] = device.volume
    data['ignored'] = [x for x in data['ignored'] if x != device.volume]


def inventory(device):
    value = read_state(device.key + '.json', {'version': 1, 'files': {}, 'excluded': []})
    if (not isinstance(value.get('files'), dict) or not isinstance(value.get('excluded'), list)
            or any(not isinstance(k, str) or not isinstance(v, dict) for k, v in value['files'].items())):
        raise ValueError('Invalid sync inventory. No changes made.')
    return value
