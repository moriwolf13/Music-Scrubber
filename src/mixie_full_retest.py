"""Retest a copy of the live library after verifying its album ZIPs."""
from contextlib import ExitStack
import hashlib
import json
import tempfile
import backups.library as backups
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
            'staging': Path(sort.staging_folder), 'provenance': sort.staging_db.root(base=rt.ROOT),
            'ledger': layout.ledger(rt.BACKUP), 'previous-retest': pointer(),
            **{n:rt.ROOT / n for n in (*rt.STATE_NAMES, '.review_artwork')},
            **{n:state / n for n in ('review-answers','album-folders','album-browser','superseded-singles')}}


def audio_file(name):
    # Flag unscannable audio in the final reconciliation instead of counting it as artwork or notes.
    return Path(name).suffix.lower() in (*constants.music_file_types,'.m4a','.aac','.ogg','.opus','.ape','.alac','.wma','.wv','.dsf')


def selection_key(library, name, files):
    """Bind the album picker to its original location and every file it showed."""
    payload = [str(library), str(sort.inbox_folder), name, files]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _retest_files(library, selection):
    if selection is None:
        return sort.file_manifest(library)
    if not isinstance(selection, dict) or not selection:
        raise ValueError('Select at least one album for retest.')
    hashes = {}
    seen = set()
    for name, key in selection.items():
        parts = name.split('/') if isinstance(name, str) else []
        if (len(parts) != 2 or not all(sort._safe_name(p) for p in parts)
                or parts[0] == backups.EXTRAS or name.casefold() in seen or not sort._is_sha256(key)):
            raise ValueError('Invalid or ambiguous retest album.')
        seen.add(name.casefold())
        files = sort.file_manifest(library / name)
        if (not any(Path(path).suffix.lower() in constants.music_file_types for path in files)
                or selection_key(library, name, files) != key):
            raise RuntimeError(f'{name} changed after the library check. Check again before retesting.')
        hashes.update({name + '/' + member: digest for member, digest in files.items()})
    return hashes


def _inventory_root():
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
    return library


def preview_full():
    """Preview names and disk space only. Preparation always computes fresh hashes."""
    library = _inventory_root()
    sizes = sort.preview_sizes(library)
    count = sum(audio_file(name) for name in sizes)
    if not count:
        raise RuntimeError('Music Library contains no audio files to retest.')
    preview(dict(library=library, size=sum(sizes.values()), audio=count, members=len(sizes)))


def inventory(selection=None):
    library = _inventory_root()
    hashes = _retest_files(library, selection)
    audio = [name for name in hashes if audio_file(name)]
    if not audio:
        raise RuntimeError('Music Library contains no audio files to retest.')
    size = sum((library / name).stat().st_size for name in hashes)
    return dict(library=library, library_hashes=hashes, size=size, audio=len(audio), members=len(hashes))


def preview(data):
    size = data['size']
    print(f"Music Library: {data['library']}\n{data['audio']} tracks and "
          f"{data['members']-data['audio']} other files · {size:,} bytes.")
    print(f"Library ZIPs: {rt.BACKUP / 'Library'}")
    print(f"Fresh copy destination: {sort.inbox_folder}")
    print('The live library stays in place. Finish pending work and empty Inbox and staging first.')
    check_ready(data)


def check_ready(data):
    import mixie
    for name in ('inbox', 'staging'):
        folder = sort._safe_directory(paths()[name], missing_ok=True)
        if folder.exists() and (any(folder.iterdir()) if name == 'inbox' else sort.file_manifest(folder)):
            raise RuntimeError(f'Finish pending work in {folder} before retesting. No folders were moved.')
    if mixie.load_review_queue():
        raise RuntimeError('Finish pending reviews before starting a library retest.')
    inbox = paths()['inbox']
    parent = next(path for path in inbox.parents if path.exists())
    if inbox.exists() and parent.stat().st_dev != inbox.stat().st_dev:
        raise RuntimeError('Select a folder inside the mounted drive as Inbox before retesting.')
    # Ingest stages its own working copy. Budget both on a shared filesystem.
    stage = paths()['staging'].parent
    need = data['size']
    if stage.stat().st_dev == parent.stat().st_dev:
        need *= 2
    else:
        backups.require_space(stage, need, data['members'])
    backups.require_space(parent, need, data['members'])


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


def album_inputs(library, hashes, *, selected=False):
    """Make sibling albums independently cleanable in a new retest copy.

    Normal Inbox drops and previously prepared sessions keep their original
    structure. Never split multidisc folders or guess who owns loose tracks.
    """
    children = {}
    reserved = {p.name.casefold() for p in library.iterdir()}
    for relative in hashes:
        path = Path(relative)
        if len(path.parts) >= 3 and (selected or path.suffix.lower() in constants.music_file_types):
            artist, album = path.parts[:2]
            children.setdefault(artist, set()).add(album)
    result = {}
    for artist, albums in sorted(children.items()):
        if not selected:
            if len(albums) < 2 or {p.name for p in (library/artist).iterdir()} != albums:
                continue
            if any(re.fullmatch(r'(?:cd|dis[ck])?[ ._-]*\d+(?:\s.*)?', a, re.I) for a in albums):
                continue
        for album in sorted(albums):
            stem = f'{artist} - {album}'.encode()[:190].decode('utf-8', 'ignore').rstrip()
            name = stem
            suffix = 1
            while name.casefold() in reserved:
                suffix += 1
                name = f'{stem} ({suffix})'
            reserved.add(name.casefold())
            result[name] = f'{artist}/{album}'
    return result


def prepare(*, selection=None):
    """Verify album ZIPs and publish a working Inbox. Never park live trees."""
    import mixie
    with rt._engine_lock(), ExitStack() as unpublished, progress.task('Music Library retest', 'Music Library'):
        data = inventory(selection)
        preview(data)
        mixie._prepare_artist_archives()
        if selection is None:
            backups.backup_library(expected=data['library_hashes'])
        else:
            # Never back up a partial album or refresh neighbouring ZIPs.
            groups = backups.groups(data['library'], data['library_hashes'])
            for (artist, album), files in sorted(groups.items()):
                with progress.task(album, 'Album backup'):
                    backups.publish(rt.BACKUP, artist, album, files)
        check_ready(data)
        inbox = paths()['inbox']
        sort._safe_directory(inbox.parent, create=True)
        incoming = Path(tempfile.mkdtemp(prefix='.mixie-incoming-', dir=inbox.parent))
        unpublished.callback(shutil.rmtree, incoming, ignore_errors=True)
        sort._safe_directory(pointer().parent, create=True)
        session_root = sort._safe_directory(rt.SESSIONS, create=True)
        session = session_root / secrets.token_hex(12)
        session.mkdir(mode=0o700)
        unpublished.callback(shutil.rmtree, session)
        record = dict(session=session.name, state='ready', hashes=data['library_hashes'],
                      library_only=True, inputs={})
        if selection is not None:
            record['selected_albums'] = sorted(selection)
        record['album_inputs'] = album_inputs(data['library'], record['hashes'], selected=selection is not None)
        moves = {Path(prefix): label for label, prefix in record['album_inputs'].items()}
        split_artists = {prefix.parent for prefix in moves}

        def destination(relative):
            parts = Path(relative).parts
            label = moves.get(Path(*parts[:2]))
            return Path(label, *parts[2:]) if label else Path(relative)

        if selection is None:
            for directory, _, _ in os.walk(data['library']):
                relative = Path(directory).relative_to(data['library'])
                if relative not in split_artists:
                    (incoming/destination(relative)).mkdir(parents=True, exist_ok=True)
        with progress.phase('Copying library into Inbox',len(record['hashes']),data['size']) as meter:
            for relative in record['hashes']:
                source, target = data['library']/relative, incoming/destination(relative)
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
        expected = {destination(path).as_posix(): digest for path, digest in record['hashes'].items()}
        if (len(expected) != len(record['hashes']) or sort.file_manifest(incoming) != expected
                or _retest_files(data['library'], selection) != record['hashes']):
            raise RuntimeError('Library or Inbox copy changed during preparation. The active library is intact.')
        for child in incoming.iterdir():
            identity = child.stat()
            record['inputs'][child.name] = dict(kind='directory' if child.is_dir() else 'file',
                                                device=identity.st_dev,inode=identity.st_ino)
        save(session,record)
        for folder, _, _ in os.walk(incoming,topdown=False):
            sort._sync_directory(folder)
        sort._sync_directory(session_root)
        sort._safe_directory(inbox, missing_ok=True)
        if inbox.exists():
            shutil.copymode(inbox, incoming)
        os.replace(incoming, inbox)  # refuses to replace a nonempty directory
        unpublished.pop_all()
        sort._sync_directory(inbox.parent)
        sort._atomic_json(pointer(), {'session': session.name})
        print(f"Fresh Inbox verified. Session {session.name}. Library unchanged.", flush=True)
        return record


def restore():
    with rt._engine_lock():
        marker = rt._json(rt.MARKER,None)
        identifier = marker.get('full_retest') if marker else current()
        if not identifier:
            raise RuntimeError('No library retest session is available for restoration.')
        session = session_path(identifier)
        record = rt._json(session/'session.json',{})
        if record.get('rollback_retired'):
            raise RuntimeError('This legacy retest was retired. Its parked work remains untouched.')
        if record.get('library_only'):
            raise RuntimeError('This retest kept the library in place. There is no parked library to restore.')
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
