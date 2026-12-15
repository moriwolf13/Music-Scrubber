"""Current-input review state and bounded, optional troubleshooting output."""
import base64
from contextlib import contextmanager, redirect_stdout
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import stat
import tempfile
import zlib

fresh = ContextVar('current_ingest', default=False)
logfile = ContextVar('current_ingest_log', default=None)
HISTORY = ('review_evidence_history','decision_history')


def prune(directory, pattern, *, pairs=False):
    if directory.is_symlink() or not directory.is_dir():
        return
    groups = {}
    for path in directory.iterdir():
        match = re.fullmatch(pattern,path.name)
        if match is None:
            continue
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(metadata.st_mode):
            group = match[1] if pairs else path.name
            groups.setdefault(group,[]).append((metadata.st_mtime_ns,path))
    newest_first = sorted(groups.values(),key=max,reverse=True)
    for entries in newest_first[2:]:
        for _,path in entries:
            path.unlink(missing_ok=True)


def prune_runs(folder):
    """Keep two Sync reports and two migration reports apart from the regular runs."""
    for kind in ('sync', 'migration', r'(?!(?:sync|migration)_)\w+'):
        prune(folder, rf'(MIXIE_{kind}_[0-9]{{8}}T[0-9]{{6}}Z_[a-f0-9]{{8}})\.(?:txt|events\.jsonl)', pairs=True)


class Tee:
    def __init__(self, terminal, stream):
        self.terminal, self.stream = terminal, stream

    def write(self, text):
        # Transient progress still reaches the terminal. The retained transcript
        # contains complete lines that can be copied without cursor controls.
        if not text.startswith('\r') and not text.endswith('\r'):
            self.stream.write(re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', text))
        return self.terminal.write(text)

    def flush(self):
        self.stream.flush()
        self.terminal.flush()

    def __getattr__(self,name):
        return getattr(self.terminal,name)


@contextmanager
def session(root):
    token = fresh.set(True)
    log_token = None
    try:
        path = Path(root)/'.mixie_logs'
        if path.is_symlink():
            raise ValueError('Unsafe MIXIE log directory.')
        path.mkdir(exist_ok=True)
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',prefix=f'MIXIE_ingest_{stamp}_',
                                         suffix='.log',dir=path,delete=False) as stream:
            log_token=logfile.set(Path(stream.name))
            try:
                with redirect_stdout(Tee(sys.stdout,stream)):
                    yield
            finally:
                prune(path,r'MIXIE_ingest_[0-9]{8}T[0-9]{6}Z_[a-z0-9_]+\.log')
                prune(path,r'operation-[a-z0-9_]+\.log')
                prune(path,r'regression-[0-9_-]+\.log')
                prune_runs(path / 'gui-runs')
    finally:
        if log_token is not None:
            logfile.reset(log_token)
        fresh.reset(token)


def trim_import_details(entry):
    """Keep the proven edition and checksums after import; discard candidate-search diagnostics."""
    evidence = entry.get('evidence') or {}
    details = evidence.pop('identity_release',None)
    if details is None:
        return False
    if evidence.get('edition') or evidence.get('partial'):
        return True
    # Older receipts predate the edition field. Only recover it when the
    # saved mapping agrees with the verified recording for every single file.
    from ingest.ownership import edition_info
    files = entry.get('input_map') or {}
    possibilities = {}
    decision = evidence.get('interpretation') or {}
    if decision.get('release_id') and decision.get('user_approved') and decision.get('release_tracks'):
        selected = edition_info(dict(compatible_ids=[decision['release_id']],interpretation=decision,
                                     release_tracks=decision['release_tracks']),{})
        if selected:
            evidence['edition'] = selected
        return True
    for release in details.get('releases') or ():
        mapped = release.get('matched') or {}
        if (not release.get('release_id') or not release.get('tracklist') or
                release.get('status')!='complete' or not release.get('tracklist_complete')
                or release.get('errors') or len(mapped)!=len(files) or set(mapped.values())!=set(files)):
            continue
        candidate = edition_info(dict(compatible_ids=[release['release_id']],release_tracks=release['tracklist']),{})
        if not candidate:
            continue
        positions = {(d,n):recording for d,n,recording in candidate['sequence']}
        try:
            matches = all(positions[tuple(str(i) for i in json.loads(slot))] ==
                          (files[source].get('identity') or {}).get('recording_id') for slot,source in mapped.items())
        except (ValueError,TypeError,KeyError):
            continue
        if matches:
            possibilities.setdefault(tuple(candidate['sequence']),[]).append(release['release_id'])
    if len(possibilities)==1:
        sequence,ids = next(iter(possibilities.items()))
        evidence['edition'] = dict(ids=sorted(set(ids)),selected=None,sequence=list(sequence))
    return True


def current_choices(service):
    """Begin a fresh run under the ingest lock. Completed import proofs live separately."""
    import sort
    decisions = Path(service.tag.script_folder)/'.mixie_state'
    for folder, pattern in (
            ('review-answers', r'[0-9a-f]{64}-(?:hold|cover)\.json'),
            ('cue-confirmations', r'[0-9a-f]{64}\.json'),
            ('purchase-choices', r'[0-9a-f]{64}\.json')):
        directory = sort._safe_directory(decisions/folder, missing_ok=True)
        if directory.is_dir():
            for answer in directory.iterdir():
                if re.fullmatch(pattern, answer.name) and not answer.is_symlink() and answer.is_file():
                    answer.unlink()
            sort._sync_directory(directory)
    service.save_review_queue([])
    path=service._state_path('.retired_reviews.json')
    path.unlink(missing_ok=True)
    old=service._retired_import_receipts()
    if any(set(v) != {'receipt'} for v in old.values()):
        service._write_state(service._state_path('.retired_import_receipts.json'),
            {'version':1,'entries':{k:{'receipt':v['receipt']} for k,v in old.items()}})
    if service._import_first_enabled():
        receipts = service._verified_imports()
        changed = False
        for entry in receipts.values():
            changed = trim_import_details(entry) or changed
        if changed:
            service._write_state(service._state_path('.verified_imports.json'), {'version':1,'entries':receipts})
    return []


def pack(q):
    row={k:v for k,v in q.items() if not fresh.get() or k not in HISTORY}
    d=row.get('details')
    if isinstance(d,dict):
        raw=json.dumps(d,ensure_ascii=False,separators=(',',':')).encode()
        if len(raw)>32768:
            row['details']={k:d[k] for k in ('kind','reason','source_fingerprint','field') if k in d}
            row['review_evidence_zlib']=base64.b64encode(zlib.compress(raw,3)).decode('ascii')
    return row


def unpack(row):
    if 'review_evidence_zlib' in row:
        blob=row.pop('review_evidence_zlib')
        row['details']=json.loads(zlib.decompress(base64.b64decode(blob,validate=True)))
    return row
