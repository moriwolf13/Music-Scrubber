"""Connect verified organized-album receipts to the physical purchase archives."""
from collections import defaultdict
from pathlib import Path
import os
import subprocess

import constants
from ingest import album_cleanup, loose_cleanup
import mixie_staging as staging
import sort


class CleanupNotice(str):
    def __new__(cls, message, album_names):
        notice = super().__new__(cls, message)
        notice.album_names = frozenset(album_names)
        return notice


def claims_for(plan, tracks):
    name = plan['import_name']
    result = defaultdict(list)
    for relative in tracks:
        leaf = Path(relative).relative_to(name).as_posix()
        for origin in plan['tracks'][leaf]:
            result[origin.split('/', 1)[0]].append(origin)
    return {name: sorted(paths) for name, paths in result.items()}


def validate_owner(row, by_name):
    entry = row['import_receipt']
    manifest = entry['source_manifest']
    name = row['import_name']
    plan = staging.checked_plan(name, manifest['provenance'])
    if (manifest['import_name'] != name or manifest['payload_hashes'] != plan['payload_hashes']
            or sorted(entry['tracks']) != row['tracks'] or set(entry['input_map']) != set(row['tracks'])
            or claims_for(plan, row['tracks']) != row['source_claims']):
        raise RuntimeError('Organized album receipt does not cover the claimed originals.')
    for source, physical in by_name.items():
        if physical['provenance']['transaction_id'] != plan['transactions'][source]:
            raise RuntimeError('Organized album points to another occurrence of the delivery.')
    for relative, mapping in entry['input_map'].items():
        leaf = Path(relative).relative_to(name).as_posix()
        source, original = plan['origins'][leaf].split('/', 1)
        digest = by_name[source]['stage_hashes'][original]
        if (digest != plan['payload_hashes'][leaf] or mapping['source_sha256'] != digest
                or row['receipt'].get(mapping['destination']) != mapping['destination_sha256']):
            raise RuntimeError('An organized working track differs from its original or output receipt.')


def _check_copies(plan, tracks, sources):
    """Independently confirm any non-byte-identical alias before publishing its first archive receipt."""
    roots = {name: sort.delivery_folder(source['provenance']) for name, source in sources.items()}
    for relative in tracks:
        leaf = Path(relative).relative_to(plan['import_name']).as_posix()
        primary = plan['origins'][leaf]
        expected = plan['payload_hashes'][leaf]
        proof = plan.get('fingerprint_copies', {}).get(leaf)
        signature = None
        for path in plan['tracks'][leaf]:
            name, member = path.split('/', 1)
            digest = sources[name]['stage_hashes'][member]
            if sources[name]['provenance']['transaction_id'] != plan['transactions'][name]:
                raise RuntimeError('Original delivery occurrence changed.')
            if path == primary and digest != expected:
                raise RuntimeError('Organized track differs from its physical original.')
            if proof is not None:
                if proof['sources'][path] != digest:
                    raise RuntimeError('A fingerprinted source differs from its archived purchase.')
                continue
            if digest == expected:
                continue
            if signature is None:
                owner, member_name = primary.split('/', 1)
                signature = staging._audio_signature(roots[owner]/member_name)[0]
            if staging._audio_signature(roots[name]/member)[0] != signature:
                raise RuntimeError('Duplicate track audio differs. Original deliveries retained.')


def _components(plans):
    # An album may span several deliveries, and each delivery may contain several albums.
    by_source = defaultdict(set)
    for name, plan in plans.items():
        for source in plan['transactions']:
            by_source[source].add(name)
    remaining = set(plans)
    while remaining:
        work = [min(remaining)]
        names, sources = set(), set()
        while work:
            name = work.pop()
            if name in names:
                continue
            names.add(name)
            for source in plans[name]['transactions'].keys() - sources:
                sources.add(source)
                work.extend(by_source[source] - names)
        remaining.difference_update(names)
        yield names, sources


def _receipts(state, component):
    return [row for row in state['finalized'].values() if row['import_name'] in component
            and row['import_receipt']['source_manifest'].get('provenance') == component[row['import_name']]]


def clean_shared_albums(service, *, apply=False):
    """Offline maintenance for folders retained by earlier runs. Leave Review untouched."""
    import mixie_finalizer as final

    state = final._state()
    total = 0
    if state['active'] is not None:
        if state['active'].get('scope') != 'album_folders':
            raise RuntimeError('Finish the interrupted delivery in Workstation → Finish verified backups and cleanup.')
        if not apply:
            raise RuntimeError('Interrupted album cleanup is pending. Use --cleanup-albums --apply to resume.')
        service.print('Rechecking the interrupted album cleanup.')
        with final.observed_archives() as proofs:
            final.resume_cleanup(allow_source_cleanup=True)
        total = len(proofs['album_folders'])
        service.print(f'Resumed cleanup cleared {total} folder(s).')
        state = final._state()
    pending = {issue['import_name'] for issue in service.load_review_queue()}
    plans = staging.records()
    errors = []
    for names, _ in _components(plans):
        component = {name: plans[name] for name in names}
        rows = _receipts(state, component)
        if not rows:
            continue
        try:
            selection = album_cleanup.select(component, rows)
            if not selection or not pending.isdisjoint(selection.plans):
                reason = ('pending review' if not pending.isdisjoint(names) else
                          'shared or incomplete source, use --compact-staging to inspect saved copies')
                service.print(f'Kept {min(names)} and linked folders together for verification. '
                              f'{len(names)} album(s) · {reason}')
                continue
            album_cleanup.clean(selection, rows, apply=apply, progress=service.print)
        except (*final.FINALIZATION_ERRORS, subprocess.SubprocessError) as error:
            if final._state()['active'] is not None:
                raise
            service.print(f'Cleanup held for {min(names)} and linked folders. {error}')
            errors.append(error)
            continue
        for folder in sorted(selection.folders):
            action = 'Cleared' if apply else 'Would clear'
            service.print(f"{action}: {selection.source['source_name']} / {folder}")
        total += len(selection.folders)
    if apply and sort.clean_album_layout():
        staging.update_browser(existing_only=True)
    service.print(f"Album folders {'cleared' if apply else 'eligible'}: {total}. Review queue unchanged.")
    if errors:
        raise errors[0]
    return total


def finish(service, albums, records, plans, batch, allow_cleanup, progress, *, selected_only=False):
    import mixie_finalizer as final

    count, errors = 0, []
    state = final._state()
    # A crash after a physical purge but before removal of the working albums
    # resumes from the durable cleanup receipt, without needing the source again.
    for names, source_names in _components(plans):
        if selected_only and names.isdisjoint(key[0] for key in albums):
            continue
        component = {name: plans[name] for name in names}
        try:
            completed = next((txn for txn in state['completed'].values()
                if {s['name'] for s in txn['sources']} == source_names
                and all((row['import_receipt']['source_manifest'].get('provenance') or {}) == component.get(row['import_name'])
                        for row in txn.get('albums', ()))
                and {row['import_name'] for row in txn.get('albums', ())} == names), None)
            if completed and all(not os.path.lexists(s['stage']) and (s['name'] in completed.get('stage_only', ()) or not os.path.lexists(s['source']))
                                 for s in completed['sources']):
                if allow_cleanup:
                    final._validate_archives(completed, batch=batch)
                    staging.retire(component.values())
                continue
            members = [album for (name, _), album in albums.items() if name in names]
            errors_before = len(errors)
            rows = _receipts(state, component)
            archived = {row['fingerprint'] for row in rows}
            sources = {s['name']: s for row in rows for s in row['sources']}
            for album in members:
                issue = service._album_issue(album)
                try:
                    pair = final._verified_entry(service, issue, records)
                    if pair is None or pair[0] in archived:
                        continue
                    fingerprint, entry = pair
                    plan = component[issue['import_name']]
                    import mixie_events
                    import mixie_progress
                    label = plan['album']
                    if plan.get('unfiled') and len(issue['tracks']) == 1:
                        label = final._relative_output(entry)[1]
                        issue = {**issue, 'album': label}
                    mixie_events.emit('backup_album', album=label, scope='Album backup')
                    with mixie_progress.task(label, 'Album backup'):
                        claims = claims_for(plan, issue['tracks'])
                        for source, paths in claims.items():
                            if source not in sources:
                                sources[source] = final._complete_source(source, paths, allow_partial=True)
                        _check_copies(plan, issue['tracks'], sources)
                        if progress:
                            progress('Verifying library backup for ' + label)
                        row, created = final._archive_album(service, issue, fingerprint, entry,
                            [sources[n] for n in claims], claims, batch=batch, delivery_artist=plan['artist'])
                    archived.add(fingerprint)
                    rows.append(row)
                    count += int(created)
                except (*final.FINALIZATION_ERRORS, subprocess.SubprocessError) as error:
                    errors.append(f"{issue['import_name']}: {error}")
            if not rows:
                continue
            covered = defaultdict(set)
            for row in rows:
                for source, paths in row['source_claims'].items():
                    if covered[source].intersection(paths):
                        raise RuntimeError('Two album receipts claim the same original track.')
                    covered[source].update(paths)
            if set(sources) != source_names or any(covered[n] != {
                    n + '/' + path for path in s['stage_hashes'] if Path(path).suffix.lower() in constants.music_file_types}
                    for n, s in sources.items()):
                if allow_cleanup:
                    loose = len(errors) == errors_before and loose_cleanup.select(service, component, rows, records)
                    if loose:
                        final._cleanup_sources([row['sources'][0] for row in rows], rows,
                                               allow_source_cleanup=True, loose_files=True)
                        if progress:
                            progress(f"Cleared {len(loose.finished)} verified loose file(s). "
                                     f"Kept {len(loose.remaining['tracks'])} unresolved file(s).")
                        continue
                    selection = album_cleanup.select(component, rows)
                    if selection:
                        album_cleanup.clean(selection, rows, apply=True, progress=progress)
                        if progress:
                            progress(f"Cleared {len(selection.folders)} verified album folders in "
                                     f"{selection.source['source_name']}. Other tracks kept for review.")
                        continue
                    for name, plan in component.items():
                        finished = {Path(t).relative_to(name).as_posix() for row in rows
                                    if row['import_name'] == name for t in row['tracks']}
                        if finished == set(plan['tracks']):
                            for row in rows:
                                if row['import_name'] == name:
                                    final._validate_archives(row, batch=batch)
                            staging.park(plan)
                if len(sources) > 3:
                    labels = f"{min(names)} ({len(sources)} verified downloads)"
                else:
                    labels = ', '.join(sorted(s['source_name'] for s in sources.values()))
                errors.append(CleanupNotice(f"{labels}: {final.SHARED_UNRESOLVED}", names))
                continue
            if allow_cleanup:
                for plan in component.values():
                    if not staging.compacted(plan) and sort.file_manifest(staging.working_folder(plan)) != plan['payload_hashes']:
                        raise RuntimeError('Organized working copy changed; keeping all originals.')
                final._cleanup_sources(list(sources.values()), rows, allow_source_cleanup=True)
                staging.retire(component.values())
                from ingest.compact import release_replaced
                release_replaced(service, sources.values(), rows)
        except (*final.FINALIZATION_ERRORS, subprocess.SubprocessError) as error:
            errors.append(CleanupNotice(f"{min(names)}" + (f" and {len(names)-1} linked folder(s)" if len(names)>1 else "") + f": {error}", names))
            if final._state()['active'] is not None:
                break
    return count, errors


def retire_direct(plans):
    import mixie_finalizer as final
    candidates = [p for p in plans.values() if p.get('direct')
                  and not os.path.lexists(Path(sort.staging_folder)/p['direct'])]
    if not candidates:
        return
    transactions = final._state()['completed'].values()
    retired = {(s['name'],s['provenance']['transaction_id']) for txn in transactions for s in txn['sources']}
    staging.retire(p for p in candidates if (p['direct'],p['transactions'][p['direct']]) in retired)
