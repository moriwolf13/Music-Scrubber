"""Release whole loose downloads that share only an organized staging view."""
from dataclasses import dataclass
import os
from pathlib import Path

from ingest import album_cleanup
import mixie_finalizer as final
import mixie_staging as staging
import sort


@dataclass
class Selection:
    plan: dict
    remaining: dict
    finished: set
    view: Path


def _partition(plan, rows):
    """Require a bijection between working files and independent Inbox deliveries."""
    name = plan['import_name']
    staging.checked_plan(name, plan)
    tracks = plan['tracks']
    if (not plan.get('unfiled') or plan.get('direct') or plan.get('fingerprint_copies')
            or set(tracks) != set(plan['payload_hashes']) or len(tracks) != len(plan['transactions'])
            or set(plan['unfiled'].values()) != set(plan['transactions'])
            or not 0 < len(rows) < len(tracks)):
        return None
    originals = set()
    for leaf, source in plan['unfiled'].items():
        record = sort.staging_provenance(source, verify_payload=False)
        if (not record or record.get('source_kind') != 'file'
                or record['source_name'] in originals):
            return None
        originals.add(record['source_name'])
        origin = source + '/' + record['source_name']
        if (not sort._safe_name(leaf) or tracks[leaf] != [origin]
                or record['transaction_id'] != plan['transactions'][source]
                or record['payload_hashes'] != {record['source_name']: plan['payload_hashes'][leaf]}):
            raise RuntimeError('Loose track no longer matches its original delivery.')

    finished = set()
    for row in rows:
        if (row['import_name'] != name or len(row['tracks']) != 1 or len(row['sources']) != 1
                or row['import_receipt']['source_manifest']['provenance'] != plan):
            return None
        leaf = Path(row['tracks'][0]).relative_to(name).as_posix()
        source = row['sources'][0]['name']
        if (leaf in finished or plan['unfiled'].get(leaf) != source
                or row['source_claims'] != {source: tracks[leaf]}):
            raise RuntimeError('Loose track ownership differs from its album receipt.')
        finished.add(leaf)

    remaining = dict(plan)
    for field in ('unfiled', 'tracks', 'origins', 'payload_hashes'):
        remaining[field] = {k: v for k, v in plan[field].items() if k not in finished}
    remaining['transactions'] = {s: plan['transactions'][s] for s in remaining['unfiled'].values()}
    staging.checked_plan(name, remaining)
    view = sort._safe_directory(sort.staging_folder) / name
    if os.path.lexists(staging._held(plan)) or os.path.lexists(staging._held(remaining)):
        raise RuntimeError('Loose track staging view is parked. Cleanup deferred.')
    return Selection(plan, remaining, finished, sort._safe_directory(view))


def _pins(service, selection):
    """Derive both fingerprints from immutable receipts, never from review input."""
    def fingerprint(plan, leaf):
        name = plan['import_name']
        manifest = {'import_name': name, 'payload_hashes': plan['payload_hashes'], 'provenance': plan}
        return final._fingerprint(service, {'import_name': name, 'tracks': [name + '/' + leaf]}, manifest)

    return {fingerprint(selection.plan, leaf): fingerprint(selection.remaining, leaf)
            for leaf in selection.remaining['tracks']}


def _has_choices(service, issue):
    return (service._pending_retry_has_user_choices(issue) or issue.get('chosen_edition')
            or issue.get('interpretation') or issue.get('apply_queue'))


def select(service, component, rows, records):
    if len(component) != 1:
        return None
    plan, = component.values()
    selection = _partition(plan, rows)
    if not selection:
        return None
    # A pending backup or saved answer still needs the original full manifest.
    archived = {r['fingerprint'] for r in rows}
    if any(key not in archived and (entry.get('source_manifest') or {}).get('provenance') == plan
           for key, entry in records.items()):
        return None
    if any(q['import_name'] == plan['import_name'] and _has_choices(service, q)
           for q in service.load_review_queue()):
        return None
    from reviewing import questions
    if any(questions.held_track(pin) or questions.selected_cover(pin) for pin in _pins(service, selection)):
        return None
    album_cleanup._check_receipts(rows)
    if sort.file_manifest(selection.view) != plan['payload_hashes']:
        raise RuntimeError('Organized loose tracks changed. Keeping all originals.')
    return selection


def _check_index(selection, *, purging):
    plans = staging.records()
    name = selection.plan['import_name']
    if (plans.get(name) != selection.plan and not (purging and plans.get(name) == selection.remaining)
            or any(set(p['transactions']) & set(selection.plan['transactions'])
                   for other, p in plans.items() if other != name)):
        raise RuntimeError('Loose track staging ownership changed during cleanup.')
    return plans


def resume_view(state):
    """Reconstruct every working path after a crash, including mid-quarantine."""
    txn = state['active']
    rows = txn['albums']
    if (not rows or txn['id'] != final._cleanup_id(txn['sources'], rows)
            or any(state['finalized'].get(row['fingerprint']) != row for row in rows)):
        raise RuntimeError('Loose cleanup journal differs from verified receipts.')
    album_cleanup._check_receipts(rows)
    selection = _partition(rows[0]['import_receipt']['source_manifest']['provenance'], rows)
    if not selection or len(txn['sources']) != len(selection.finished):
        raise RuntimeError('Invalid loose file cleanup inventory.')
    _check_index(selection, purging=txn['phase'] == 'purging')
    actual = sort.file_manifest(selection.view)
    if not selection.remaining['payload_hashes'].items() <= actual.items() <= selection.plan['payload_hashes'].items():
        raise RuntimeError('Unresolved tracks changed during loose file cleanup.')
    return selection


def rebind(service, issues, pins):
    """Carry forward only unchanged, unapproved diagnostics for surviving files."""
    changed = False
    for issue in issues:
        details = issue.get('details') or {}
        # An interrupted move may have invalidated the top-level fingerprint.
        # The provider's original evidence still has to match the exact old pin.
        old = issue.get('source_fingerprint', details.get('source_fingerprint'))
        if (old in pins and details.get('source_fingerprint', old) == old
                and not _has_choices(service, issue) and service.review_fingerprint(issue) == pins[old]):
            issue['source_fingerprint'] = pins[old]
            if 'source_fingerprint' in details:
                details['source_fingerprint'] = pins[old]
            changed = True
    return changed


def finish(selection, rows):
    """The journal stays active until both the index and queue are durable."""
    import mixie
    plans = _check_index(selection, purging=True)
    name = selection.plan['import_name']
    if sort.file_manifest(selection.view) != selection.remaining['payload_hashes']:
        raise RuntimeError('Loose track staging inventory changed during cleanup.')
    if plans[name] != selection.remaining:
        staging._save({**plans, name: selection.remaining})
    pins = _pins(mixie, selection)
    issues = mixie.load_review_queue()
    # Older interrupted batches may already have queued these exact tracks
    # for backup. Retire only those rows, preserving unrelated review history.
    completed = {tuple(row['tracks']) for row in rows}
    retired = [q for q in issues if q['import_name'] == name and tuple(q['tracks']) in completed]
    if retired:
        kept = mixie._retire_absent_review_issues(retired)
        issues = [q for q in issues if q not in retired or q in kept]
    if rebind(mixie, issues, pins) or retired:
        mixie.save_review_queue(issues)
    proofs = final._observed.get()
    if proofs is not None:
        proofs.setdefault('loose_pins', {}).update(pins)
    for row in rows:
        final._observe(row, row)
