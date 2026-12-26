"""Independent preview and approval for live staging. Never retire backup history."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import re
import zipfile

from backups import library, retirement
from backups.coverage import Coverage
from ingest import album_cleanup, finalize_staging, records, staging_extras
import mixie_archive_layout as layout
import mixie_finalizer as final
import mixie_staging as stage
import sort

ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError, zipfile.BadZipFile)


def _strings(value):
    if isinstance(value, dict):
        for key, part in value.items():
            yield key
            yield from _strings(part)
    elif isinstance(value, (list, tuple)):
        for part in value:
            yield from _strings(part)
    elif isinstance(value, str):
        yield value


def _check_idle():
    if final._state()['active']:
        raise RuntimeError('Finish interrupted import cleanup before compacting staging.')
    for journal in ('stage-intake.json', 'source-relocation.json', 'album-replacement.json'):
        if os.path.lexists(records.root() / journal):
            raise RuntimeError('Resume the interrupted staging operation first.')


def _unfinished():
    # Album assembly uses a temporary directory beside the index or on the
    # staging volume. Intake and retirement folders have different owners.
    areas = {Path(sort.staging_folder), records.root(), records.media(), sort.original_store()}
    return sorted(p for area in areas if area.is_dir() for p in area.iterdir()
                  if p.name.startswith('.mixie-pending-'))


def _receipts():
    """Only import recognized, committed records. Preserve foreign JSON and journals."""
    result = {}
    for path in sorted(records.root().glob('*.json')):
        if path.name == records.ALBUMS:
            data = layout.read(path)
            if data != {'version': 1, 'albums': stage.records()}:
                raise ValueError('Unexpected album index. Keep the original.')
        elif re.fullmatch('[0-9a-f]{64}\\.json', path.name):
            data = layout.read(path)
            if not isinstance(data, dict) or data.get('kind') != 'staged_import':
                continue
            name = data['import_name']
            if sort._provenance_path(name) != path or sort.staging_provenance(name, verify_payload=False) != data:
                raise ValueError(f'Changed import receipt {path.name}. Keep the original.')
        else:
            continue
        result[path] = data
    return result


def _move_registry():
    """Only move the legacy control files once the old media tree is empty."""
    old = records.legacy()
    if records.root() != old or not records.database().exists():
        records.prune_empty()
        return
    drops = sort.original_store()
    if drops.exists() and not any(drops.iterdir()):
        drops.rmdir()
    for path in old.iterdir():
        if path.name not in (records.DATABASE, '.lock') and not re.fullmatch('[0-9a-f]{64}\\.adopted\\.json', path.name):
            return
        layout.regular(path)
    target = records.current()
    sort._safe_directory(target.parent, create=True)
    layout.rename_noreplace(old, target)
    sort._sync_directory(target.parent)
    sort._sync_directory(old.parent)


def _inventory(folder):
    return {p.relative_to(folder).as_posix(): library._stamp(p) for p in layout._files(folder)
            if p.name != '.lock' or p.parent != records.root()}


def _stamp_tree(root):
    return (str(root), _inventory(root))


def _covered_files(folder, files, coverage, exact, keep_extras):
    """Check every audio file even if an earlier booklet needs preserving."""
    extras = {}
    for leaf, digest in files.items():
        if digest in exact:
            continue
        if Path(leaf).suffix.lower() not in stage.AUDIO and staging_extras.supported(leaf):
            extras[leaf] = digest
        elif not coverage._matches(leaf, digest, lambda name: (folder/name).open('rb')):
            raise RuntimeError(f'No verified library and backup match for {leaf}')
    if extras and not keep_extras:
        raise RuntimeError(f'Unmatched extras including {next(iter(extras))}. Preview with --keep-extras.')
    return extras


def _receipt_checks(plan, rows, batch):
    if not rows:
        raise RuntimeError('No completed album receipt')
    tracks = [Path(t).relative_to(plan['import_name']).as_posix() for row in rows for t in row['tracks']]
    if Counter(tracks) != Counter(plan['tracks'].keys()):
        raise RuntimeError('Unfinished or overlapping track claims')
    album_cleanup._check_receipts(rows)
    final._validate_archives({'albums': rows}, batch=batch)


def _size(value):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024:
            break
        value /= 1024
    return f'{value:,.2f} {unit}'


def _count(count, text):
    return f"{count} {text}" + ('' if count == 1 else 's')


def _bytes(folder):
    return sum(p.stat().st_size for p in layout._files(folder))


class Preview:
    def __init__(self, service, progress, *, keep_extras=False):
        self.keep_extras = keep_extras
        self.extras = {}
        self.service = service
        self.progress = progress
        self.state = final._state()
        self.plans = stage.records()
        self.issues = service.load_review_queue()
        self.pending = {i['import_name'] for i in self.issues}
        self.imports = [service._verified_imports(), service.load_completed_reviews()]
        self.pins = set(_strings([self.issues, *self.imports, self.plans, self.state]))
        self.receipts = _receipts()
        self.drops = {}
        self.views = {}
        self.groups = []
        self.keep = []
        self.unfinished = _unfinished()
        self.interrupted = {}
        self.diagnostics = []
        self.blocked = False
        self.coverage = None
        self.coverage_error = None
        self.batch = final._SharedOriginalBatchProof()
        self.library = sort._safe_directory(sort.music_library_folder)
        self.backups = sort._safe_directory(final._root())
        self.before = self.inventory()

    def inventory(self):
        return [_stamp_tree(path) for path in (self.library, self.backups / 'Library',
                Path(sort.staging_folder), records.root(), Path(sort.inbox_folder))]

    def _read_library(self):
        if self.coverage_error is not None:
            raise RuntimeError(self.coverage_error)
        if self.coverage is None:
            self.progress('Checking the local Music Library against the current album ZIPs')
            try:
                hashes = retirement._readback(self.backups, self.library, self.progress)
            except ERRORS as exc:
                # One damaged ZIP must not trigger a full library read for every source.
                self.coverage_error = str(exc)
                raise
            self.coverage = Coverage(self.library, hashes)
            self.exact = set(hashes.values())

    def matches(self, folder, files):
        self._read_library()
        extra = _covered_files(folder, files, self.coverage, self.exact, self.keep_extras)
        if extra:
            self.extras[folder] = staging_extras.Extras.inspect(self.backups, folder, extra)

    @property
    def can_apply(self):
        return not self.blocked and bool(self.paths or self.receipts)

    def _retained_originals(self, wanted):
        """Use a receipt as a lookup hint. Recheck the retained file itself."""
        root = sort.original_store()
        found = set()
        if not wanted or not root.is_dir():
            return found
        for path in sorted(root.iterdir()):
            if path in self.paths or path in self.unfinished:
                continue
            try:
                source = sort.staging_provenance(path.name, verify_payload=False)
                if not source or sort.delivery_folder(source) != path:
                    continue
                for name, digest in source['payload_hashes'].items():
                    if digest in wanted and digest not in found:
                        candidate = path / name
                        layout.regular(candidate)
                        if sort.file_checksum(candidate).hex() == digest:
                            found.add(digest)
            except ERRORS:
                # An invalid or unavailable receipt cannot establish coverage.
                continue
            if found == wanted:
                break
        return found

    def _inspect_unfinished(self, folder):
        relative = folder.relative_to(sort.script_folder)
        label = f'Interrupted work · {relative}'
        self.progress('Checking ' + str(relative))
        try:
            if (folder.parent not in (records.root(), Path(sort.staging_folder))
                    or not re.fullmatch(r'\.mixie-pending-album-[a-z0-9_]{8}', folder.name)
                    or not folder.is_dir() or folder.is_symlink()):
                raise RuntimeError('Unrecognized or unfinished operation')
            label = f'Interrupted album · {relative} · {_size(_bytes(folder))}'
            if any(folder.name in pin for pin in self.pins):
                raise RuntimeError('A review or import still references this folder')
            # _build only ever creates a single child named album. A file
            # outside it is never a cleanup candidate, even if bytes match.
            if set(folder.iterdir()) != {folder/'album'} or not (folder/'album').is_dir():
                raise RuntimeError('Unexpected working folder layout')
            files = sort.file_manifest(folder)
            sort._validate_payload_manifest(files, case_sensitive=True)
            label += ' · ' + _count(len(files), 'file')
            if not any(Path(name).suffix.lower() in stage.AUDIO for name in files):
                raise RuntimeError('No recognizable tracks to verify')
            # A half-built album has no commit receipt of its own. Every
            # file must have an exact survivor. A retagged recording also
            # needs verified audio in the current library and its album ZIP.
            self._read_library()
            changed = {n: h for n, h in files.items() if h not in self.exact}
            label += f' · {len(files)-len(changed)}/{len(files)} exact library and ZIP matches'
            originals = self._retained_originals(set(changed.values()))
            audio = {n for n, h in changed.items() if Path(n).suffix.lower() in ('.flac', '.mp3')
                     and self.coverage._matches(n, h, lambda leaf: (folder/leaf).open('rb'))}
            if changed:
                retained = sum(h in originals for h in changed.values())
                label += (f' · Remaining files with matching backed-up audio {len(audio)}/{len(changed)}'
                          f' · Exact saved source {retained}/{len(changed)}')
            missing = [n for n, h in changed.items() if n not in audio or h not in originals]
            if missing:
                examples = ', '.join(missing[:3])
                raise RuntimeError(f'Could not verify {_count(len(missing), "file")} including {examples}')
            self.interrupted[folder] = files
            self.diagnostics.append(label)
        except ERRORS as exc:
            self.blocked = True
            self.diagnostics.append(f'{label} · Kept for recovery · {exc}')

    def detached(self, folder):
        """An unindexed delivery may be a user's last copy, even with empty Inbox."""
        name = folder.name
        source = sort.staging_provenance(name)
        if (not source or source.get('album_storage') != 'private'
                or sort.delivery_folder(source) != folder or source.get('adopted_legacy')):
            raise RuntimeError('Unrecognized saved source')
        if (os.path.lexists(Path(sort.inbox_folder)/source['source_name'])
                or os.path.lexists(Path(sort.staging_folder)/name)):
            raise RuntimeError('Source still present in Inbox or staging')
        if (source['transaction_id'] in self.pins or name in self.pins
                or source.get('retired_albums')):
            raise RuntimeError('Source still referenced by a review, import or recovery receipt')
        if not any(Path(n).suffix.lower() in stage.AUDIO for n in source['payload_hashes']):
            raise RuntimeError('No recognized audio in source')
        self.matches(folder, source['payload_hashes'])
        self.drops[folder] = source['payload_hashes']

    def component(self, names, sources):
        plans = {n: self.plans[n] for n in sorted(names)}
        rows = finalize_staging._receipts(self.state, plans)
        if not self.pending.isdisjoint(names | sources):
            raise RuntimeError('Pending review. Finish Review first')
        if any(os.path.lexists(Path(sort.staging_folder)/n) for n in names | sources):
            raise RuntimeError('Active staged files. Finish the import first')
        if not all(stage.parked(plan) for plan in plans.values()):
            raise RuntimeError('Staging index includes a missing working album')
        for name, plan in plans.items():
            if name not in self.views:
                _receipt_checks(plan, [row for row in rows if row['import_name'] == name], self.batch)
        by_name = {s['name']: s for row in rows for s in row['sources']}
        if set(by_name) != sources:
            raise RuntimeError('Source ownership is incomplete')
        group = list(by_name.values())
        for src in group:
            if (src['provenance'].get('album_storage') != 'private'
                    or os.path.lexists(src['source'])):
                raise RuntimeError('Source is still in use. Finish verified backups and cleanup')
        final._check_cleanup_claims({'sources': group, 'albums': rows, 'stage_only': sorted(sources)})
        for src in group:
            final._check_retained_source(src, stage_only=True)
            self.matches(Path(src['stage']), src['stage_hashes'])
        self.groups.append((plans, group, rows))

    def inspect(self):
        linked = set()
        for names, sources in finalize_staging._components(self.plans):
            linked.update(sources)
            for name in sorted(names):
                plan = self.plans[name]
                if not os.path.lexists(stage._held(plan)):
                    continue
                self.progress('Checking parked album · ' + name)
                try:
                    if name in self.pending:
                        raise RuntimeError('Awaiting review')
                    _receipt_checks(plan, finalize_staging._receipts(self.state, {name: plan}), self.batch)
                    stage.check_view(plan)
                    self.views[name] = plan
                except ERRORS as exc:
                    self.keep.append(f'{name} · {exc}')
            try:
                if not all(n in self.views or stage.compacted(self.plans[n]) for n in names):
                    raise RuntimeError('Contains unverified or active album work')
                self.component(names, sources)
            except ERRORS as exc:
                self.keep.append(f'{min(names)} ({len(names)} albums, {len(sources)} sources) · {exc}')
        root = sort.original_store()
        for folder in sorted(root.iterdir()) if root.is_dir() else []:
            if folder.name in linked or folder in self.unfinished:
                continue
            self.progress('Checking saved source · ' + folder.name)
            try:
                layout.directory(folder)
                self.detached(folder)
            except ERRORS as exc:
                self.keep.append(f'{folder.name} · {exc}')
        known = {stage._held(p) for p in self.plans.values()}
        area = records.media()
        for item in sorted(area.iterdir()) if area.exists() else []:
            if item.is_dir() and item != root and item not in known and item not in self.unfinished:
                self.keep.append(f'{item.name} · No active album mapping, kept for recovery')
        self.paths = {**self.drops,
                      **{stage._held(p): p['payload_hashes'] for p in self.views.values()}}
        for _, group, _ in self.groups:
            for source in group:
                self.paths[Path(source['stage'])] = source['stage_hashes']
        # A later source can block the entire group. Do not copy extras
        # unless the group was approved as a whole.
        self.extras = {p: e for p, e in self.extras.items() if p in self.paths}
        self.extra_count = sum(len(e.files) for e in self.extras.values())
        self.extra_bytes = sum(e.size for e in self.extras.values() if not e.exists)
        # A saved source scheduled for removal cannot also prove that an
        # interrupted copy will have a byte-identical survivor.
        for folder in self.unfinished:
            self._inspect_unfinished(folder)
        self.paths.update(self.interrupted)
        self.eligible = sum(_bytes(p) for p in self.paths)
        self.check()
        self.token = '' if self.blocked else retirement._id([
            'staging-v3', self.keep_extras,
            {str(p): (str(e.destination), e.files, e.size, e.exists) for p, e in self.extras.items()},
            self.before, self.plans, self.issues, self.imports, self.state, self.groups,
            {str(p): data for p, data in self.paths.items()},
            {str(p): data for p, data in self.receipts.items()}])[:20]
        return self

    def check(self):
        _check_idle()
        if (_unfinished() != self.unfinished or self.inventory() != self.before
                or self.state != final._state() or stage.records() != self.plans
                or self.service.load_review_queue() != self.issues
                or [self.service._verified_imports(), self.service.load_completed_reviews()] != self.imports):
            raise RuntimeError('Storage changed while checking. Run the preview again.')

    def summary(self, *, details_first=False):
        counts = [(len(self.drops), 'independent source'), (len(self.views), 'parked album'),
                  (len(self.groups), 'fully verified group'), (len(self.receipts), 'JSON record')]
        if self.interrupted:
            counts.insert(-1, (len(self.interrupted), 'interrupted album'))
        lines = list(self.diagnostics)
        if self.blocked:
            lines.append('Staging cleanup and record conversion paused. Preserve the unfinished work.')
        status = 'Verified' if self.blocked else 'Eligible'
        lines.extend([f'{status} staging copies · {_size(self.eligible)} (file sizes)',
                      ' · '.join(_count(n, label) for n, label in counts)])
        if self.extras:
            lines.append(f'Preserve {_count(self.extra_count, "extra file")} in .backups/Recovery/Extras '
                         f'· {_size(self.extra_bytes)} to copy · Net file size reduction '
                         f'{_size(self.eligible - self.extra_bytes)}')
        try:
            hashes = self.coverage.hashes if self.coverage is not None else None
            held = retirement.retest_summary(self.state, hashes, self.library)
        except ERRORS:
            held = 'Could not inspect retest receipts'
        if held:
            lines.append(held + '. Staging cleanup leaves history in place.')
        labels = {stage._held(plan): name for name, plan in self.views.items()}
        details = [f'{status} · {_size(_bytes(p))} · {labels.get(p, p.name)}' for p in self.paths]
        details.extend(f'Preserve · {_size(e.size)} · {_count(len(e.files), "extra file")} · {p.name}'
                       for p, e in self.extras.items())
        details.extend('Kept · ' + line for line in self.keep)
        return '\n'.join(details + lines if details_first else lines + details)

    def apply(self, token):
        if self.blocked:
            raise RuntimeError('Unverified unfinished work. No cleanup started. Preview staging again.')
        if not self.can_apply or not token or self.token != token:
            raise RuntimeError('Staging preview changed. No cleanup started. Preview again.')
        self.check()
        if self.extras:
            # Copy only unmatched extras, never an audio tree. Any failure
            # here leaves all staged originals and their records in place.
            for folder, extra in self.extras.items():
                self.progress('Verifying extras · ' + folder.name)
                extra.save(folder)
            self.check()
        for folder, files in self.interrupted.items():
            stage.remove_copy(folder, files)
        if _unfinished():
            raise RuntimeError('Unfinished work detected. Preserve it and preview again.')
        records.migrate(self.receipts)
        for plan in self.views.values():
            stage.compact_view(plan)
        for plans, group, rows in self.groups:
            for src in group:
                extra = self.extras.get(Path(src['stage']))
                if extra:
                    extra.verify()
            if any(os.path.lexists(s['source']) for s in group):
                raise RuntimeError('An Inbox delivery reappeared. Preview again.')
            final._cleanup_sources(group, rows, allow_source_cleanup=True, require_stage_only=True)
            stage.retire(plans.values())
        for folder, files in self.drops.items():
            if folder in self.extras:
                self.extras[folder].verify()
            if os.path.lexists(Path(sort.inbox_folder)/sort.staging_provenance(folder.name)['source_name']):
                raise RuntimeError('An Inbox delivery reappeared. Preview again.')
            stage.remove_copy(folder, files)
        _move_registry()


def run(service, token=None, progress=print, *, keep_extras=False):
    base = sort._safe_directory(sort.script_folder)
    for folder in (Path(sort.staging_folder), Path(sort.inbox_folder), Path(sort.music_library_folder)):
        sort._safe_directory(folder, missing_ok=True)
    for source in (Path(sort.inbox_folder), Path(sort.music_library_folder)):
        for work in (records.root(), Path(sort.staging_folder), base / '.backups'):
            if work.is_relative_to(source) or source.is_relative_to(work):
                raise RuntimeError('Overlapping storage folders. Nothing changed.')
    _check_idle()
    if token is None:
        return Preview(service, progress, keep_extras=keep_extras).inspect()
    with sort._staging_lock():
        preview = Preview(service, progress, keep_extras=keep_extras).inspect()
        preview.apply(token)
        return preview


def cli(service, args):
    keep_extras = args[:1] == ['--keep-extras']
    if keep_extras:
        args = args[1:]
    if args and (len(args) != 2 or args[0] != '--apply' or not re.fullmatch('[0-9a-f]{20}', args[1])):
        raise ValueError('Use --compact-staging for a fresh preview.')
    result = run(service, args[1] if args else None, keep_extras=keep_extras)
    if args:
        print(f'Staging cleanup finished · {_size(result.eligible)} in working copies removed '
              f'· {_size(result.extra_bytes)} in new extras · {_count(len(result.receipts), "record")} consolidated')
        print('Library, existing backups and Review unchanged.')
        if result.extras:
            print('Preserved extras in .backups/Recovery/Extras.')
        return
    from backups.storage import history_sizes, staging_sizes
    print(result.summary(details_first=True))
    print(' · '.join(f'{name} {_size(total)}' for name, total in staging_sizes().items()))
    try:
        history = history_sizes()
    except ERRORS as error:
        print(f'History totals unavailable · {error}')
    else:
        if any(history.values()):
            print('Outside staging · ' + ' · '.join(f'{k} {_size(v)}' for k, v in history.items() if v))
    print('Preview only. No albums, backups or staging records changed.')
    if result.can_apply:
        if result.paths:
            print('Applying removes the listed working copies, including their original tags.')
        else:
            print('Only staging records would change. No music copies would be removed.')
        if result.receipts:
            print('Older releases cannot read the new database. Review the preview before applying.')
        flag = ' --keep-extras' if keep_extras else ''
        print('.venv/bin/python -B mixie.py --compact-staging' + flag + ' --apply ' + result.token)


def _references(value, transaction):
    if isinstance(value, dict):
        return transaction in value or any(_references(v, transaction) for k, v in value.items()
                                           if k != 'previous_stage')
    if isinstance(value, list):
        return any(_references(v, transaction) for v in value)
    return value == transaction


def release_replaced(service, sources, rows):
    """Drop a redundant private snapshot only after its replacement finalized."""
    for source in sources:
        proof = source['provenance']
        previous = proof.get('previous_stage')
        if not (proof.get('staging_input') and isinstance(previous, dict) and len(previous) == 1):
            continue
        name, transaction = next(iter(previous.items()))
        old = sort.staging_provenance(name, verify_payload=False)
        if (not old or old.get('album_storage') != 'private' or old.get('transaction_id') != transaction
                or old.get('retired_albums') or old.get('adopted_legacy')
                or any(name in plan['transactions'] for plan in stage.records().values())):
            continue
        originals = sort.delivery_folder(old)
        if not originals.exists():
            continue
        # A source shared by multiple editions or still linked to another
        # import cannot be retired by this transaction.
        if _references([service.load_review_queue(), service.load_completed_reviews(),
                        service._verified_imports(), final._state()], transaction):
            continue
        if Counter(old['payload_hashes'].values()) != Counter(source['stage_hashes'].values()):
            continue
        captured = {leaf: digest for leaf, digest in source['stage_hashes'].items()
                    if Path(leaf).suffix.lower() in stage.AUDIO}
        if Counter(captured.values()) != Counter(h for n, h in old['payload_hashes'].items()
                                                if Path(n).suffix.lower() in stage.AUDIO):
            continue
        assets = {h for n, h in old['payload_hashes'].items() if Path(n).suffix.lower() not in stage.AUDIO}
        if not assets <= {h for row in rows for h in row['library_hashes'].values()}:
            continue
        if sort.file_manifest(originals) != old['payload_hashes']:
            raise RuntimeError('Earlier working copy changed. Kept for review.')
        stage.remove_copy(originals, old['payload_hashes'])
        records.prune_empty()
