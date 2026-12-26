"""Staging receipts. Never create a database during inspection or in an album.

Keep the legacy root authoritative while deliveries there are still in use.
A legacy JSON is authoritative until we have copied, read back and retired it.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3

import sort

DATABASE = 'staging.sqlite3'
WORK = '.mixie-work'
ALBUMS = 'albums-v1.json'


def legacy():
    return Path(sort.script_folder) / '.staging-provenance'


def current():
    return Path(sort.script_folder) / '.mixie_state' / 'ingest'


def root(*, create=False, base=None):
    base = Path(sort.script_folder) if base is None else base
    old = base / '.staging-provenance'
    main = base / '.mixie_state' / 'ingest'
    if os.path.lexists(old):
        if os.path.lexists(main):
            raise RuntimeError('Two staging registries found. Preserve both and check the installation.')
        return sort._safe_directory(old)
    return sort._safe_directory(main, create=create, missing_ok=not create)


def media(*, create=False):
    if root() == legacy():
        return legacy()
    return sort._safe_directory(Path(sort.staging_folder) / WORK, create=create, missing_ok=not create)


def database():
    return root() / DATABASE


@contextmanager
def connection(*, write=False):
    directory = root(create=write)
    path = directory / DATABASE
    for suffix in ('', '-journal', '-wal', '-shm'):
        item = path.with_name(path.name + suffix)
        if os.path.lexists(item) and (item.is_symlink() or not item.is_file() or item.stat().st_nlink != 1):
            raise ValueError(f'Unsafe staging database file: {item}')
    try:
        if write and not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        mode = 'rw' if write else 'ro'
        db = sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True)
        try:
            db.execute('PRAGMA trusted_schema = OFF')
            if write:
                db.execute('PRAGMA synchronous = FULL')
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS records (name TEXT PRIMARY KEY, body TEXT NOT NULL)')
            with db:
                yield db
        finally:
            db.close()
        if write:
            sort._sync_directory(directory)
    except sqlite3.Error as exc:
        raise RuntimeError(f'Cannot access staging receipts. Keep all copies. {exc}') from exc


def read(path):
    if os.path.lexists(path):
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f'Unsafe staging receipt: {path}')
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict):
            raise ValueError('Invalid staging receipt.')
        return value
    if not os.path.lexists(database()):
        return None
    with connection() as db:
        row = db.execute('SELECT body FROM records WHERE name=?', (path.name,)).fetchone()
    if not row:
        return None
    value = json.loads(row[0])
    if not isinstance(value, dict):
        raise ValueError('Invalid stored staging receipt.')
    return value


def store(db, name, value):
    body = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    db.execute('INSERT OR REPLACE INTO records VALUES (?,?)', (name, body))


def write(path, value):
    if os.path.lexists(path):
        # Keep using an existing receipt until explicit migration succeeds.
        read(path)
        sort._atomic_json(path, value)
    else:
        with connection(write=True) as db:
            store(db, path.name, value)


def revision(path):
    for item in (path, database()):
        if os.path.lexists(item):
            st = item.lstat()
            if item.is_symlink() or not item.is_file() or st.st_nlink != 1:
                raise ValueError(f'Unsafe staging record: {item}')
            return item, st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size
    return None


def refers_to(keys):
    """Search logical receipt bodies across SQLite page boundaries."""
    if not os.path.lexists(database()):
        return False
    with connection() as db:
        return any(any(key in body.encode('utf-8') for key in keys)
                   for (body,) in db.execute('SELECT body FROM records'))


def migrate(receipts):
    """One commit before any unlink. Replaying after interruption is safe."""
    if not receipts:
        return
    with connection(write=True) as db:
        for path, data in receipts.items():
            if read(path) != data:
                raise RuntimeError('Receipt changed. Preview again.')
            old = db.execute('SELECT body FROM records WHERE name=?', (path.name,)).fetchone()
            if old is not None and json.loads(old[0]) != data:
                raise RuntimeError('Conflicting legacy and database records. Both retained.')
            store(db, path.name, data)
    with connection() as db:
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise RuntimeError('Staging database verification failed. Receipts retained.')
        for path, data in receipts.items():
            row = db.execute('SELECT body FROM records WHERE name=?', (path.name,)).fetchone()
            if not row or json.loads(row[0]) != data or read(path) != data:
                raise RuntimeError('Receipt comparison failed. Preview again.')
    for path, data in receipts.items():
        if read(path) != data:
            raise RuntimeError('Receipt changed during migration.')
        path.unlink()
    sort._sync_directory(root())


def prune_empty():
    """Only remove empty MIXIE-owned work directories, never user content."""
    if root() == legacy():
        return
    area = media()
    for entry in (area / 'original-drops', area):
        if os.path.lexists(entry) and not any(sort._safe_directory(entry).iterdir()):
            entry.rmdir()
            sort._sync_directory(entry.parent)


def clear_marker(name):
    if not os.path.lexists(database()):
        return
    with connection(write=True) as db:
        db.execute("DELETE FROM records WHERE name=?", (name,))
