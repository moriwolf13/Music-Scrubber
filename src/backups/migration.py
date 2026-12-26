"""Retire legacy media only with fresh proof and an explicit second command.

A recovery copies selected recordings to Inbox. It cannot authorize cleanup.
The separate finish operation never considers an Inbox copy a library backup.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

from backups import library as backup
from backups import retirement
import constants
import mixie_archive_layout as layout
import mixie_shared_originals as shared
import sort

PARKED = ('library', 'inbox', 'staging', 'provenance')


@dataclass(frozen=True)
class Recovery:
    path: Path
    members: tuple
    name: str
    sha: str
    revision: tuple
    size: int

    @contextmanager
    def open(self):
        if backup._stamp(self.path) != self.revision:
            raise RuntimeError('Recovery source changed. Preview again.')
        with ExitStack() as stack:
            stream = stack.enter_context(self.path.open('rb'))
            for name in self.members:
                saved = stack.enter_context(zipfile.ZipFile(stream))
                stream = stack.enter_context(saved.open(name))
            yield stream
        if backup._stamp(self.path) != self.revision:
            raise RuntimeError('Recovery source changed. No files published.')


def _safe_text(value):
    return ''.join(c if c.isprintable() else '_' for c in str(value))


def _copy(tracks, inbox):
    """Verify the entire drop under a temporary name before publishing it in Inbox."""
    inbox = sort._safe_directory(inbox, create=True)
    drop = inbox / ('Recovered-' + retirement._id(sorted(t.sha for t in tracks))[:16])
    if os.path.lexists(drop):
        raise ValueError(f'Recovery already exists in {drop}. Nothing overwritten.')
    backup.require_space(inbox, sum(t.size for t in tracks), len(tracks))
    work = Path(tempfile.mkdtemp(dir=inbox, prefix='.mixie-recover-'))
    try:
        expected = {}
        for i, track in enumerate(tracks, 1):
            name = Path(track.name)
            # Do not extract archive paths. Use short, ordinary filenames and
            # a unique suffix to preserve variants and case-sensitive names.
            stem = sort.safe_path_part(_safe_text(name.stem))[:42].strip('. ') or 'Track'
            leaf = f'{stem} [{track.sha[:16]}]{name.suffix.lower()}'
            print(f'[{i}/{len(tracks)}] Recovering {leaf}', flush=True)
            with track.open() as source, (work / leaf).open('xb') as dest:
                shutil.copyfileobj(source, dest, 1024**2)
                dest.flush()
                os.fsync(dest.fileno())
            expected[leaf] = track.sha
        if sort.file_manifest(work) != expected:
            raise ValueError('Recovered file verification failed. All sources kept.')
        sort._sync_directory(work)
        layout.rename_noreplace(work, drop)
        sort._sync_directory(inbox)
    finally:
        if work.exists():
            shutil.rmtree(work)
    return f'Copied {len(tracks)} verified files to {drop}. Run Auto-Ingest when ready. History kept.'


class Migration:
    def __init__(self, operation='preview', token='', numbers=(), progress=lambda *_: None):
        if operation not in ('preview', 'recover', 'finish'):
            raise ValueError('Unknown migration action.')
        self.operation, self.token = operation, token
        self.numbers = sorted(set(numbers))
        self.progress = progress
        self.candidates = {}
        self.tracks = []
        self.parked = {}
        self.folders = []
        self.summary = ''
        self.preview_summary = ''
        self.eligible = 0
        self.inbox = Path(sort.inbox_folder)
        self.changed_receipts = 0
        self.retest_summary = ''
        self.protected = []

    def event(self, message):
        self.progress(_safe_text(message))

    def collect(self, source, name, sha):
        """List exact duplicates once. Keep differing versions separately."""
        if sha in self.candidates:
            return
        sort._validate_payload_manifest({name: sha})
        path, *members = source
        if path.is_dir():
            path = path / name
        elif members != ['original']:
            members.append(name)
        before = backup._stamp(path)
        candidate = Recovery(path, tuple(members), name, sha, before, 0)
        with candidate.open() as stream:
            size = stream.seek(0, os.SEEK_END)
        self.candidates[sha] = Recovery(path, tuple(members), name, sha, before, size)

    def parked_tree(self, doc, data, coverage, queue, pins):
        """Never follow historical live paths or remove whole retest directories."""
        session = doc.parent
        if (data.get('session') != session.name or data.get('state') != 'ready'
                or not isinstance(data.get('items'), dict) or not data.get('hashes')):
            self.protected.append(f'{session.name} · no verified parked inventory')
            return
        sort._validate_payload_manifest(data['hashes'], case_sensitive=True)
        expected = 'FullLibrary-' + retirement._id(data['hashes'])[:20] + '.zip'
        if Path(data.get('snapshot', '')).name != expected:
            self.protected.append(f'{session.name} · unrecognized restore point')
            return
        sources = set(coverage.hashes.values())
        for section in PARKED:
            if data['items'].get(section, {}).get('present') is not True:
                continue
            tree = session / 'trees' / section / 'previous'
            if not os.path.lexists(tree):
                continue
            layout.directory(tree)
            self.folders.append(tree)
            device = session.stat().st_dev
            from sync.devices import mounts
            if any(m == tree or tree in m.parents for m in mounts()):
                raise ValueError('Mounted filesystem in previous retest. Kept.')
            entries = retirement._files(tree)
            for i, (path, stamp) in enumerate(sorted(entries.items()), 1):
                short = path.relative_to(tree).as_posix()
                self.event(f'Checking previous {section} · {i}/{len(entries)} · {path.name}')
                if stamp[0] != device or str(path) in pins:
                    reason = 'different filesystem' if stamp[0] != device else 'active receipt dependency'
                    self.protected.append(f'{section}/{short} · {reason}')
                    continue
                suffix = path.suffix.lower()
                if section == 'library' and suffix == '.zip':
                    # A ZIP saved in Music Library is a library file. Its original
                    # container must still be present, even if the songs match.
                    sha = layout._sha(path)
                    ok = sha in sources and data['hashes'].get(short) == sha
                elif suffix == '.zip':
                    try:
                        with zipfile.ZipFile(path) as saved:
                            sort._zip_members(saved, enforce_limits=True, case_sensitive=True)
                            contents = shared._zip_hashes(saved)
                            ok = coverage.covered(short, contents, saved.open, (path,))
                    except (ValueError, zipfile.BadZipFile, NotImplementedError):
                        ok = False
                else:
                    sha = layout._sha(path)
                    if suffix in constants.music_file_types:
                        ok = coverage._matches(short, sha, lambda _: path.open('rb'))
                        if not ok:
                            self.collect((tree,), short, sha)
                    else:
                        # Protect settings, unrecognized sidecars and other work.
                        ok = sha in sources
                    if section == 'library' and data['hashes'].get(short) != sha:
                        ok = False
                if backup._stamp(path) != stamp:
                    raise RuntimeError('Parked work changed. Retry the preview.')
                if ok:
                    queue(path, f'previous retest {section}', stamp)
                    self.parked[doc] = data
                else:
                    self.protected.append(f'{section}/{short} · no verified replacement')

    def review(self, base, totals, changes):
        self.tracks = sorted(self.candidates.values(), key=lambda t: (t.name.casefold(), t.sha))
        signature = [(str(t.path), t.members, t.name, t.sha, t.revision) for t in self.tracks]
        check = retirement._id(['migration-v1', base, str(self.inbox), signature])[:20]
        self.eligible = sum(totals.values())
        summary = [f'{self.eligible / 1024**3:.2f} GiB eligible · {len(self.tracks)} unmatched recordings',
                   f'{self.changed_receipts} completed album receipts can use current backups.']
        summary += [f'{k} · {v / 1024**3:.2f} GiB' for k, v in sorted(totals.items())]
        if self.retest_summary:
            summary.append(self.retest_summary)
        if changes:
            summary.append('Finishing permanently ends rollback for ' +
                           ', '.join(sorted(doc.parent.name for doc in changes)))
        if self.protected:
            summary += ['Protected · ' + _safe_text(p) for p in self.protected[:12]]
            if len(self.protected) > 12:
                summary.append(f'And {len(self.protected)-12} further protected items.')
        self.summary = '\n'.join(summary)
        self.preview_summary = self.summary
        print(self.summary)
        if self.operation == 'preview':
            self.token = check
            for i, track in enumerate(self.tracks, 1):
                print(f'[{i}] {_safe_text(track.name)} · {track.size:,} bytes · {track.sha[:10]}')
            print('Preview only. No music moved or deleted.')
            if self.tracks:
                print('To copy selected recordings into Inbox, replace NUMBERS with comma-separated row numbers:')
                print(f'.venv/bin/python mixie.py --migrate-backups --recover {check} NUMBERS')
            if self.eligible or self.changed_receipts:
                print('Permanent cleanup discards older metadata and covered downloads and ends listed rollback rights.')
                print(f'.venv/bin/python mixie.py --migrate-backups --finish {check}')
            return False
        if self.token != check:
            raise RuntimeError('Migration preview changed. No changes made. Preview again.')
        if self.operation == 'recover':
            if not self.numbers or not all(1 <= n <= len(self.tracks) for n in self.numbers):
                raise ValueError('Choose valid recording numbers from this preview.')
            self.summary = _copy([self.tracks[n-1] for n in self.numbers], self.inbox)
            print(self.summary)
            return False
        if not (self.eligible or self.changed_receipts):
            raise ValueError('No verified history to retire.')
        self.event('Rechecking the live library before removing verified copies')
        return True

    def run(self):
        import archive
        from mixie_runlog import save_report
        root = Path(archive.backup_folder)
        outcome = [f'Action · {self.operation}']
        try:
            if os.path.lexists(root.parent / '.mixie-retest-in-progress.json'):
                raise ValueError('Finish the interrupted retest first.')
            self.event('Verifying the current library and album ZIPs')
            retirement.retire(migration=self)
        except Exception as error:
            outcome.append(f'Stopped · {type(error).__name__} · {error}')
            raise
        finally:
            # No confirmation token, recovery command or executable state.
            if self.preview_summary and self.preview_summary != self.summary:
                outcome.append(self.preview_summary)
            outcome.append(self.summary)
            shown = 12 if self.preview_summary else 0
            outcome.extend('Protected · ' + _safe_text(p) for p in self.protected[shown:])
            outcome.extend(f'[{i}] {_safe_text(t.name)} · {t.size:,} bytes'
                           for i, t in enumerate(self.tracks, 1))
            if self.operation == 'recover':
                outcome.append('Selected rows · ' + ', '.join(map(str, self.numbers)))
            if not save_report(root.parent, 'migration', outcome):
                self.summary += '\nCould not save migration history. Copy these results before closing.'
        return self


def cli(args):
    if not args:
        return Migration().run()
    if len(args) == 2 and args[0] == '--finish':
        return Migration('finish', args[1]).run()
    if len(args) == 3 and args[0] == '--recover' and re.fullmatch(r'\d+(,\d+)*', args[2]):
        return Migration('recover', args[1], map(int, args[2].split(','))).run()
    raise ValueError('Run --migrate-backups without arguments for a fresh preview.')
