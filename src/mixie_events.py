"""Optional, one-way MIXIE GUI events; no dependency on Textual or ingest state.

The GUI supplies a private inherited pipe. Ordinary CLI use emits nothing.
Each event is advisory presentation data, never authority to import or clean up.
Failure to deliver GUI events must never alter audio processing decisions.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path

_observer = ContextVar('mixie_event_observer', default=None)


@contextmanager
def observe(callback):
    token = _observer.set(callback)
    try:
        yield
    finally:
        _observer.reset(token)


VERSION = 1
FIELDS = ('album', 'album_artist', 'date', 'genre', 'track_total', 'disc_total')
TRACK_FIELDS = ('title', 'artist', 'track_number', 'disc_number')


def track_key(path):
    """Stable within a run; avoid embedding absolute file paths in GUI events."""
    return hashlib.sha256(os.fsencode(str(Path(path).absolute()))).hexdigest()[:24]


def album_key(album):
    if album.get('_event_album_id'):
        return album['_event_album_id']
    names = sorted(str(Path(row['path']).absolute()) for row in album.get('tracks', ()))
    payload = json.dumps([album.get('album'), names], ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]


def _tag(row, field):
    value = row.get(field) or ()
    if isinstance(value, (tuple, list, set)):
        return ' / '.join(str(item) for item in value) if value else ''
    return str(value) if value else ''


def display_album(album, resolved=None):
    """Name a loose track without changing its source tags or review identity."""
    name = str(album.get('album') or 'Unknown album')
    rows = album.get('tracks') or []
    if len(rows) == 1 and name.strip().casefold() in ('', 'unknown album', 'unknown'):
        return resolved or _tag(rows[0], 'title') or Path(rows[0].get('path') or '').stem or name
    return name


def album_snapshot(album):
    """A copy of the local metadata, not online proof of any of these tags."""
    rows = album.get('tracks') or []
    tracks = []
    for row in sorted(rows, key=lambda item: str(item.get('path') or '')):
        path = row['path']
        tracks.append({
            'id': track_key(path), 'filename': Path(path).name,
            'tags': {field: _tag(row, field) for field in (*FIELDS, *TRACK_FIELDS)},
        })
    summary = {}
    for field in FIELDS:
        all_values = [_tag(row, field) for row in rows]
        unique = set(all_values)
        summary[field] = (all_values[0] if len(unique) == 1 else '[mixed]' if unique else '')
    if summary['album'] in ('', '[mixed]'):
        summary['album'] = str(album.get('album') or summary['album'])
    return {'album_id': album_key(album), 'album': display_album(album),
            'tags': summary, 'tracks': tracks, 'track_count': len(tracks)}


def enabled():
    descriptor = os.environ.get('MIXIE_EVENT_FD')
    return bool(_observer.get() or (descriptor and descriptor.isdecimal() and int(descriptor) > 2))


def emit(kind, **fields):
    """Write newline-delimited JSON only to GUI-owned inherited FD, when present."""
    observer = _observer.get()
    if observer is not None:
        try:
            observer(dict(v=VERSION, type=kind, **fields))
        except (OSError, ValueError, TypeError):
            pass
        return
    descriptor = os.environ.get('MIXIE_EVENT_FD')
    if descriptor is None or not descriptor.isdecimal():
        return
    try:
        fd = int(descriptor)
        if fd <= 2:
            return
        data = json.dumps({'v': VERSION, 'type': kind, **fields}, ensure_ascii=False,
                          separators=(',', ':'), default=str).encode('utf-8') + b'\n'
        sent = 0
        while sent < len(data):
            n = os.write(fd, data[sent:])
            if n <= 0:
                break
            sent += n
    except (OSError, ValueError, TypeError, OverflowError):
        # UI telemetry can never change ingest outcomes or remove source files.
        pass


@contextmanager
def provider_activity(name):
    active = enabled()
    if active:
        emit('provider', name=name, waiting=True)
    try:
        yield
    finally:
        if active:
            emit('provider', name=name, waiting=False)
