"""Byte and file progress for real backup work, independent of archive decisions."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from zipfile import ZipInfo, ZIP64_LIMIT

import mixie_events

_job = ContextVar('mixie_backup_job', default=None)
_meter = ContextVar('mixie_backup_meter', default=None)


@contextmanager
def task(album=None, scope=None):
    parent = _job.get() or {}
    token = _job.set({'album':album or parent.get('album', ''), 'scope':scope or parent.get('scope', 'Album backup')})
    try:
        yield
    finally:
        _job.reset(token)


def enabled():
    return _job.get() is not None and mixie_events.enabled()


class Meter:
    def __init__(self, phase, count, size):
        self.data = dict(_job.get(), phase=phase, files_total=count, files_done=0,
                         bytes_total=size, bytes_done=0, filename='')
        self.last = 0
        self.publish()

    def publish(self):
        self.last = monotonic()
        mixie_events.emit('backup_progress', **self.data)

    def begin(self, name):
        self.data['filename'] = str(name)

    def advance(self, amount):
        self.data['bytes_done'] += amount
        if monotonic() - self.last >= 0.35:
            self.publish()

    def done(self):
        self.data['files_done'] += 1
        if self.data['files_done'] == self.data['files_total'] or monotonic()-self.last >= 0.35:
            self.publish()


@contextmanager
def phase(label, count, size):
    meter = Meter(label,count,size) if enabled() else None
    token = _meter.set(meter)
    try:
        yield meter
    finally:
        _meter.reset(token)


def current():
    return _meter.get()


def copy_stream(source, destination, meter=None):
    while chunk := source.read(1024*1024):
        destination.write(chunk)
        if meter:
            meter.advance(len(chunk))


def write_member(zipped, source, name, meter):
    if meter is None:
        zipped.write(source, arcname=name)
        return
    info = ZipInfo.from_file(source, name)
    info.compress_type = zipped.compression
    if hasattr(info, "compress_level"):
        info.compress_level = zipped.compresslevel
    else:
        info._compresslevel = zipped.compresslevel  # Python 3.12 and earlier
    meter.begin(name)
    with Path(source).open('rb') as incoming, zipped.open(info, 'w', force_zip64=info.file_size >= ZIP64_LIMIT) as outgoing:
        copy_stream(incoming,outgoing,meter)
    meter.done()

