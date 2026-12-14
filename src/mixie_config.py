"""Validated machine-local settings shared by MIXIE's CLI and storage modules.

Paths are resolved when modules start. Changing storage paths requires restarting
MIXIE; existing audio, archive receipts, and staging are never moved here.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import tempfile
from urllib.parse import unquote, urlparse

import constants

ROOT = Path(__file__).absolute().parent.parent
SETTINGS_PATH = ROOT / '.mixie-settings.json'
SCHEMA = 1
FILENAME_FORMATS = {
    'title': ('Title', ('title',)),
    'artist_title': ('Artist - Title', ('artist', 'title')),
    'artist_album_number_title': ('Artist - Album - Track number - Title', ('artist', 'album', 'number', 'title')),
    'number_title': ('Track number - Title', ('number', 'title')),
    'album_title': ('Album - Title', ('album', 'title')),
}


def track_stem(style, artist, album, number, title):
    values = dict(artist=artist, album=album, number=f'{number:02d}' if number is not None else '', title=title)
    return ' - '.join(values[field] for field in FILENAME_FORMATS[style][1] if values[field])


DEFAULT_THEME = {
    'header': '#b37aff', 'accent': '#44e8f2', 'gold': '#dcb150',
    'success': '#4edba1', 'warning': '#ffc659', 'error': '#ff667d',
    'muted': '#a09eb8',
}


def release_countries(release):
    """Include all documented markets when a release has several release events."""
    values = [release.get('country')]
    if isinstance(release.get('countries'), (list, tuple)):
        values.extend(release['countries'])
    events = release.get('release-event-list')
    for event in events if isinstance(events, (list, tuple)) else ():
        area = event.get('area') if isinstance(event, dict) else None
        if isinstance(area, dict) and isinstance(area.get('iso-3166-1-code-list'), (list, tuple)):
            values.extend(area['iso-3166-1-code-list'])
    return sorted({v.upper() for v in values if isinstance(v, str) and len(v) == 2 and v.isascii() and v.isalpha()})


def region_rank(release, preferred):
    countries = release_countries(release)
    if preferred in countries:
        return 0
    return 1 if 'XW' in countries else 2


def defaults():
    return {
        'version': SCHEMA,
        'inbox': str(ROOT / constants.inbox_folder_name),
        'music_library': str(ROOT.parent / constants.library_folder_name),
        'theme': dict(DEFAULT_THEME),
        'review_timeout_seconds': 90,
        'release_region': 'US',
        'recording_edit': 'explicit',
        'filename_format': 'title',
        'backup_retention': 'Ask',
    }


def _inside(path, other):
    return path == other or other in path.parents


def _check_path(path, *, allow_missing=False):
    if (not isinstance(path, str) or not path or not Path(path).is_absolute()
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise ValueError('Storage path must be an absolute directory path.')
    candidate = Path(os.path.abspath(path))
    if any(parent.is_symlink() for parent in (candidate, *candidate.parents)):
        raise ValueError(f'Symbolic links are not allowed in storage path: {candidate}')
    if not allow_missing and not candidate.is_dir():
        raise ValueError(f'Directory does not exist: {candidate}')
    if candidate.exists() and not candidate.is_dir():
        raise ValueError(f'Not a directory: {candidate}')
    return candidate


def validate(settings, *, require_paths=True):
    required = {'version', 'inbox', 'music_library', 'theme', 'review_timeout_seconds'}
    if (not isinstance(settings, dict) or settings.get('version') != SCHEMA
            or not required <= settings.keys() <= required | {'release_region', 'recording_edit', 'filename_format', 'backup_retention'}):
        raise ValueError('Invalid MIXIE settings format or version.')
    if settings.setdefault('backup_retention', 'Ask') not in ('Ask', 'Retain', 'Remove'):
        raise ValueError('Choose Ask, Retain or Remove for missing albums.')
    style = settings.setdefault('filename_format', 'title')
    if not isinstance(style, str) or style not in FILENAME_FORMATS:
        raise ValueError('Unknown track filename format.')
    # Older settings acquire the two release preferences on their next save.
    region = settings.get('release_region', 'US')
    if not isinstance(region, str) or len(region) != 2 or not region.isascii() or not region.isalpha():
        raise ValueError('Enter a two-letter release region such as US, GB, JP or XW for Worldwide.')
    settings['release_region'] = region.upper()
    settings.setdefault('recording_edit', 'explicit')
    if settings['recording_edit'] not in ('explicit', 'clean'):
        raise ValueError('Choose clean or explicit for otherwise equivalent recordings.')
    known_defaults = defaults()
    inbox = _check_path(settings['inbox'], allow_missing=(not require_paths or settings['inbox'] == known_defaults['inbox']))
    library = _check_path(settings['music_library'], allow_missing=(not require_paths or settings['music_library'] == known_defaults['music_library']))
    backup = ROOT / constants.backup_folder_name
    staging = ROOT / constants.staging_folder_name
    forbidden = (ROOT, backup, staging, ROOT / 'src', ROOT / 'tests', ROOT / '.git', ROOT / '.venv')
    for name, path in (('Inbox', inbox), ('Music Library', library)):
        if _inside(ROOT, path):
            raise ValueError(f'{name} cannot contain the MIXIE project.')
        if any(_inside(path, item) for item in forbidden):
            if not (name == 'Inbox' and path == ROOT / constants.inbox_folder_name):
                raise ValueError(f'{name} overlaps MIXIE runtime or source files.')
    if _inside(inbox, library) or _inside(library, inbox):
        raise ValueError('Inbox and Music Library cannot overlap or contain each other.')
    theme = settings['theme']
    if not isinstance(theme, dict) or set(theme) != set(DEFAULT_THEME):
        raise ValueError('Theme must define exactly the supported color roles.')
    for key, value in theme.items():
        if (not isinstance(value, str) or len(value) != 7 or value[0] != '#'
                or any(char not in '0123456789abcdefABCDEF' for char in value[1:])):
            raise ValueError(f'Invalid theme hex value for {key}.')
    seconds = settings['review_timeout_seconds']
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 5 <= seconds <= 600:
        raise ValueError('Review timeout must be between 5 and 600 seconds.')
    return settings


def _safe_record(path):
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError(f'Unsafe MIXIE settings file: {path}')
    if path.parent.is_symlink():
        raise ValueError('Unsafe MIXIE settings directory.')


def load():
    _safe_record(SETTINGS_PATH)
    has_saved = SETTINGS_PATH.exists()
    if not has_saved:
        result = defaults()
    else:
        if SETTINGS_PATH.stat().st_size > 64 * 1024:
            raise ValueError('MIXIE settings file is unexpectedly large.')
        result = json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))
    return validate(result, require_paths=has_saved)


def save(settings):
    validate(settings)
    _safe_record(SETTINGS_PATH)
    descriptor, temporary = tempfile.mkstemp(prefix='.mixie-settings-', dir=ROOT)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as target:
            json.dump(settings, target, sort_keys=True, ensure_ascii=False, indent=2)
            target.write('\n')
            target.flush()
            os.fsync(target.fileno())
        os.chmod(temporary, 0o600)
        _safe_record(SETTINGS_PATH)
        os.replace(temporary, SETTINGS_PATH)
        folder = os.open(ROOT, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    finally:
        Path(temporary).unlink(missing_ok=True)


def parse_dropped_path(raw):
    """Accept absolute paths, terminal-escaped spaces and file:// drag-and-drop."""
    value = str(raw).strip()
    if not value:
        raise ValueError('No path provided.')
    if value.lower().startswith('file://'):
        address = urlparse(value)
        if address.netloc not in ('', 'localhost'):
            raise ValueError('Remote file URIs are not supported.')
        value = unquote(address.path)
    elif not (Path(value).expanduser().is_absolute() and Path(value).expanduser().is_dir()):
        try:
            tokens = shlex.split(value)
        except ValueError as exc:
            raise ValueError('Unclosed quotes in pasted path.') from exc
        if len(tokens) == 1:
            value = tokens[0]
        elif value[0] in ('"', "'"):
            raise ValueError('Please drag or paste one directory at a time.')
        # Unquoted paths with spaces are ordinary directory names.
    return str(_check_path(str(Path(value).expanduser())))


def storage_paths():
    state = load()
    return {'inbox': Path(state['inbox']), 'music_library': Path(state['music_library'])}
