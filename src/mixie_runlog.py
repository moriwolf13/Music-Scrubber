"""Private, bounded run reports. Music operations never replay these files."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import stat
import uuid


def _directory(path):
    # Reject symlinked path components and non-directories, including parent.
    for ancestor in reversed((path, *path.parents)):
        if ancestor.exists() or ancestor.is_symlink():
            if not stat.S_ISDIR(ancestor.lstat().st_mode):
                raise ValueError(f'Unsafe GUI log directory: {ancestor}')
        else:
            ancestor.mkdir(mode=0o700)
    return path


class ReviewTranscript:
    """Append late Review results to the same run, including after a GUI restart."""
    def __init__(self, path, metadata):
        self.text_path = path
        self._identity = (metadata.st_dev, metadata.st_ino)

    @classmethod
    def for_review(cls, root):
        folder = _directory(Path(root).absolute() / '.mixie_logs' / 'gui-runs')
        files = []
        for path in folder.glob('MIXIE_*.txt'):
            match = re.fullmatch(r'MIXIE_(?:ingest|repair|review)_([0-9]{8}T[0-9]{6}Z)_[0-9a-f]{8}\.txt', path.name)
            if match:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    files.append((match[1], info.st_mtime_ns, path, info))
        if files:
            _, _, path, info = max(files)
            return cls(path, info)
        recorder = RunRecorder(root, 'review')
        recorder.close()
        return recorder

    def close(self):
        """Review uses a fresh descriptor per append."""

    def append_review(self, line):
        """The scan child has closed its streams by the time the owner opens Review."""
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0) | os.O_NONBLOCK
        descriptor = os.open(self.text_path, flags)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            file = os.fstat(output.fileno())
            if (not stat.S_ISREG(file.st_mode) or file.st_nlink != 1
                    or (file.st_dev, file.st_ino) != self._identity):
                raise ValueError('The run transcript changed before the review result was recorded.')
            output.write(line)

    def read_text(self):
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | os.O_NONBLOCK
        with os.fdopen(os.open(self.text_path, flags), 'r', encoding='utf-8', errors='replace') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) != self._identity:
                raise ValueError('The run transcript changed. Reopen the run history.')
            return stream.read()

class RunRecorder(ReviewTranscript):
    def __init__(self, root, operation):
        if not operation.isidentifier():
            raise ValueError('Unexpected operation name.')
        folder = _directory(Path(root).absolute() / '.mixie_logs' / 'gui-runs')
        name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        stem = f'MIXIE_{operation}_{name}_{uuid.uuid4().hex[:8]}'
        self.text_path = folder / (stem + '.txt')
        self.events_path = folder / (stem + '.events.jsonl')
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        text_fd = os.open(self.text_path, flags, 0o600)
        try:
            events_fd = os.open(self.events_path, flags, 0o600)
        except BaseException:
            os.close(text_fd)
            self.text_path.unlink(missing_ok=True)
            raise
        super().__init__(self.text_path, os.fstat(text_fd))
        self._text = os.fdopen(text_fd, 'w', encoding='utf-8', newline='')
        self._events = os.fdopen(events_fd, 'w', encoding='utf-8', newline='')
        self.text_error = None
        self.event_error = None

    def write_text(self, text):
        if self.text_error is not None:
            return
        try:
            self._text.write(text)
            self._text.flush()
        except OSError as exc:
            self.text_error = str(exc)

    def write_event(self, event):
        if self.event_error is not None:
            return
        try:
            if 'cover_preview' in event:
                event = {k: v for k, v in event.items() if k != 'cover_preview'}
            self._events.write(json.dumps(event, ensure_ascii=False) + '\n')
            self._events.flush()
        except (OSError, TypeError, ValueError) as exc:
            self.event_error = str(exc)

    def close(self):
        for stream in (self._text, self._events):
            if not stream.closed:
                try:
                    stream.close()
                except OSError as exc:
                    self.text_error = str(exc)
        from reviewing.session import prune_runs
        prune_runs(self.text_path.parent)


def save_report(root, operation, lines):
    """Keep a plain text report for the existing run collector, including after exit."""
    from reviewing.session import prune_runs
    if operation not in ('sync', 'migration'):
        raise ValueError('Unknown report type.')
    try:
        directory = _directory(Path(root).absolute() / '.mixie_logs' / 'gui-runs')
        when = datetime.now(timezone.utc)
        stamp = when.strftime('%Y%m%dT%H%M%SZ')
        path = directory / f'MIXIE_{operation}_{stamp}_{uuid.uuid4().hex[:8]}.txt'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8', errors='replace') as output:
            print(operation.capitalize(), when.isoformat(timespec='seconds'), file=output)
            for line in lines:
                print(str(line).replace(str(Path.home()) + '/', '~/'), file=output)
        prune_runs(directory)
        return path
    except (OSError, ValueError):
        # An unavailable log folder must not turn a successful transfer into a retry.
        return None

