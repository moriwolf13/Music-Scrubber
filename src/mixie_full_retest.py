"""Run a fresh ingest from an independently verified snapshot of the tagged library."""
from contextlib import ExitStack
import os
from pathlib import Path
import re
import secrets
import shutil

import constants
import mixie_archive_layout as layout
import mixie_progress as progress
import mixie_retest as rt
import sort


def pointer():
    return rt.ROOT / '.mixie_state' / 'current-library-retest.json'


def session_path(identifier):
    if not isinstance(identifier, str) or not re.fullmatch('[0-9a-f]{24}', identifier):
        raise ValueError('Invalid library retest session.')
    return sort._safe_directory(rt.SESSIONS / identifier)


def current():
    record = rt._json(pointer(), None)
    return record.get('session') if record else None


def paths():
    state = rt.ROOT / '.mixie_state'
    return {'library': Path(sort.music_library_folder), 'inbox': Path(sort.inbox_folder),
            'staging': Path(sort.staging_folder), 'provenance': rt.ROOT / '.staging-provenance',
            'ledger': layout.ledger(rt.BACKUP), 'previous-retest': pointer(),
            **{n:rt.ROOT / n for n in (*rt.STATE_NAMES, '.review_artwork')},
            **{n:state / n for n in ('review-answers','album-folders','album-browser','superseded-singles')}}


def audio_file(name):
    # Flag unscannable audio in the final reconciliation instead of counting it as artwork or notes.
    return Path(name).suffix.lower() in (*constants.music_file_types,'.m4a','.aac','.ogg','.opus','.ape','.alac','.wma','.wv','.dsf')


def inventory():
    if os.path.lexists(rt.MARKER):
        raise RuntimeError('Restore the interrupted retest before starting another.')
    if rt.finalizer._state()['active']:
        raise RuntimeError('Finish the active archive cleanup before retesting.')
    roots = paths()
    library = sort._safe_directory(roots['library'])
    inbox = sort._safe_directory(roots['inbox'], missing_ok=True)
    for key, value in roots.items():
        sort._safe_directory(value.parent, missing_ok=True)
        if value.is_symlink():
            raise ValueError(f'Unsafe retest path: {value}')
    for a in (inbox, library):
        for b in (rt.BACKUP, rt.SESSIONS, roots['staging'], roots['provenance'], pointer().parent):
            if a == b or a in b.parents or b in a.parents:
                raise ValueError(f'Storage paths overlap: {a} and {b}')
    if inbox == library or library in inbox.parents or inbox in library.parents:
        raise ValueError('Inbox and Music Library paths overlap.')
    hashes = sort.file_manifest(library)
    audio = [name for name in hashes if audio_file(name)]
    if not audio:
        raise RuntimeError('Music Library contains no audio files to retest.')
    size = sum((library / name).stat().st_size for name in hashes)
    return dict(library=library, library_hashes=hashes, size=size, audio=len(audio))


def preview(data):
    size = data['size']
    print(f"Music Library: {data['library']}\n{data['audio']} tracks and "
          f"{len(data['library_hashes'])-data['audio']} other files · {size:,} bytes.")
    import mixie
    snapshot = rt._library_snapshot_path(data['library_hashes'])
    if mixie._import_first_enabled():
        snapshot = layout.state(rt.BACKUP)/'library-snapshots'/snapshot.name
    print(f"Recovery ZIP: {snapshot}")
    print(f"Fresh copy destination: {sort.inbox_folder}")
    print('The current library, Inbox, staging and review queue will be held together for restoration.')
    for label, path in [('Inbox copy',Path(sort.inbox_folder).parent), ('Recovery ZIP',rt.BACKUP.parent)]:
        print(f'{label} · {shutil.disk_usage(path).free:,} bytes available on {path}')


def holdings(session, key, live):
    # Rename each tree on its own filesystem, including a custom external library or Inbox.
    if live.parent.stat().st_dev == session.stat().st_dev:
        return session / 'trees' / key
    return live.parent / ('.mixie-retest-' + session.name + '-' + key)


def move(src, dst):
    if os.path.lexists(dst):
        raise RuntimeError(f'Recovery destination is occupied: {dst}')
    src.rename(dst)
    sort._sync_directory(dst.parent)
    if src.parent != dst.parent:
        sort._sync_directory(src.parent)


def save(session, data):
    sort._atomic_json(session / 'session.json', data)


def space_for(data):
    needed = {}
    snapshot = rt._library_snapshot_path(data['library_hashes'])
    for location in [Path(sort.inbox_folder)] + ([] if snapshot.exists() else [snapshot.parent]):
        existing = next(p for p in (location,*location.parents) if p.exists())
        device = existing.stat().st_dev
        n = needed.get(device,0) + data['size']
        if n > shutil.disk_usage(existing).free:
            raise RuntimeError(f'Insufficient space on {existing} for {n:,} bytes of library backup and Inbox copy.')
        needed[device] = n


def prepare():
    with rt._engine_lock(), ExitStack() as unpublished, progress.task('Music Library retest','Full Music Library'):
        import mixie
        # Use the same archive layout the subsequent normal ingest will open.
        if os.path.lexists(rt.MARKER):
            raise RuntimeError('Restore the interrupted retest before starting another.')
        if not layout.active(rt.BACKUP) and mixie._import_first_enabled():
            mixie._prepare_artist_archives()
        data = inventory()
        preview(data)
        space_for(data)
        roots = paths()
        rt.BACKUP.mkdir(exist_ok=True)
        snapshot = rt._publish_library_snapshot(data)
        # Existing homes of optional state may never have been created.
        for path in roots.values():
            sort._safe_directory(path.parent, create=True)
        session_root = sort._safe_directory(rt.SESSIONS, create=True)
        session = session_root / secrets.token_hex(12)
        session.mkdir(mode=0o700)
        unpublished.callback(shutil.rmtree,session)
        sort._sync_directory(session_root)
        record = dict(session=session.name,state='preparing',hashes=data['library_hashes'],
                      snapshot=str(snapshot),items={},inputs={})
        for key, live in roots.items():
            base = holdings(session,key,live)
            base.mkdir(mode=0o700, parents=True)
            if session not in base.parents:
                unpublished.callback(shutil.rmtree,base)
            record['items'][key] = dict(live=str(live), present=os.path.lexists(live))
            if key in ('library','inbox','staging'):
                (base/'next').mkdir()
            elif key == 'ledger' and layout.active(rt.BACKUP):
                sort._atomic_json(base/'next', rt.FINALIZER_CLEAR)
            elif key == 'previous-retest':
                sort._atomic_json(base/'next', {'session':session.name})
        save(session,record)
        incoming = holdings(session,'inbox',roots['inbox'])/'next'
        sort._atomic_json(rt.MARKER,dict(full_retest=session.name))
        unpublished.callback(rt.MARKER.unlink, missing_ok=True)
        for directory, _, _ in os.walk(data['library']):
            (incoming/Path(directory).relative_to(data['library'])).mkdir(parents=True,exist_ok=True)
        with progress.phase('Copying library into Inbox',len(record['hashes']),data['size']) as meter:
            for relative in record['hashes']:
                source, target = data['library']/relative, incoming/relative
                target.parent.mkdir(parents=True,exist_ok=True)
                if meter:
                    meter.begin(relative)
                with source.open('rb') as origin, target.open('xb') as output:
                    progress.copy_stream(origin,output,meter)
                    output.flush()
                    os.fsync(output.fileno())
                shutil.copystat(source,target)
                if meter:
                    meter.done()
        if sort.file_manifest(incoming) != record['hashes'] or sort.file_manifest(data['library']) != record['hashes']:
            raise RuntimeError('Library or Inbox copy changed during preparation. The active library is intact.')
        for child in incoming.iterdir():
            identity = child.stat()
            record['inputs'][child.name] = dict(kind='directory' if child.is_dir() else 'file',
                                                device=identity.st_dev,inode=identity.st_ino)
        save(session,record)
        for folder, _, _ in os.walk(incoming,topdown=False):
            sort._sync_directory(folder)
        unpublished.pop_all()  # The durable marker now owns recovery across every live rename.
        for key, item in record['items'].items():
            live = roots[key]
            base = holdings(session,key,live)
            if item['present']:
                move(live,base/'previous')
            if (base/'next').exists():
                move(base/'next',live)
        record['state'] = 'ready'
        save(session,record)
        rt.MARKER.unlink()
        sort._sync_directory(rt.ROOT)
        print(f"Fresh Inbox verified. Session {session.name}. Recovery ZIP: {snapshot}",flush=True)
        return record


def restore():
    with rt._engine_lock():
        marker = rt._json(rt.MARKER,None)
        identifier = marker.get('full_retest') if marker else current()
        if not identifier:
            raise RuntimeError('No library retest session is available for restoration.')
        session = session_path(identifier)
        record = rt._json(session/'session.json',{})
        roots = paths()
        if set(record.get('items',{})) != set(roots):
            raise RuntimeError('Retest recovery inventory is incomplete.')
        for key, live in roots.items():
            if record['items'][key]['live'] != str(live):
                raise RuntimeError(f'Restore the original path setting for {key} before recovering.')
        if rt.finalizer._state()['active'] and not marker:
            raise RuntimeError('Finish the current cleanup before restoring the previous library.')
        sort._atomic_json(rt.MARKER,dict(full_retest=identifier))
        for key in reversed(list(roots)):
            live = roots[key]
            base = sort._safe_directory(holdings(session,key,live))
            previous, after = base/'previous', base/'after'
            if record['items'][key]['present'] and not os.path.lexists(previous):
                if not os.path.lexists(live):
                    raise RuntimeError(f'Previous state is missing for {key}.')
                continue  # Never switched, or restored before an interruption.
            if os.path.lexists(live):
                move(live,after)
            if os.path.lexists(previous):
                move(previous,live)
        record['state'] = 'restored'
        save(session,record)
        rt.MARKER.unlink()
        sort._sync_directory(rt.ROOT)
        print(f'Previous library, Inbox and pending work restored. Retest outputs retained in session {identifier}.')


def bind(provenance):
    if provenance.get('state') != 'committed':
        return
    identifier = current()
    if not identifier:
        return
    import mixie_retest_report as reconciliation
    name = provenance['source_name']
    data = reconciliation.details(identifier)
    input_file = Path(sort.inbox_folder)/name
    occurrence = data['inputs'].get(name)
    if not occurrence or not input_file.exists() or input_file.is_symlink():
        return
    st = input_file.stat()
    if (occurrence != dict(kind=provenance['source_kind'],device=st.st_dev,inode=st.st_ino)
            or reconciliation.deliveries(identifier).get(name) != provenance.get('payload_hashes')):
        return
    folder = session_path(identifier)
    path = folder/'occurrences.json'
    bound = rt._json(path,{})
    if name not in bound:
        bound[name] = dict(name=provenance['import_name'],transaction=provenance['transaction_id'])
        sort._atomic_json(path,bound)
