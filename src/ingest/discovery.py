"""Enroll physical staging inputs under the existing staging lock."""
import json
import os
from pathlib import Path
from uuid import uuid4

import sort


def _journal():
    import mixie_staging as stage
    return stage._location().with_name('stage-intake.json')


def resume():
    """A rename stays on the staging filesystem. Either location can finish a capture."""
    import mixie_staging as stage
    journal = _journal()
    if not os.path.lexists(journal):
        return
    if journal.is_symlink() or not journal.is_file():
        raise ValueError('Invalid staging intake journal.')
    data = json.loads(journal.read_bytes())
    record = data['record']
    name = record['staging_input']
    managed = record['import_name']
    if (not sort._safe_name(name) or name.startswith('.') or name == managed
            or record.get('state') != 'committed' or record.get('source_kind') != 'directory'
            or record.get('kind') != 'staged_import' or len(record['transaction_id']) != 32
            or any(c not in '0123456789abcdef' for c in record['transaction_id'])
            or record['source_name'] != 'stage-only-' + record['transaction_id']
            or managed != sort.staging_import_name(record['source_name'], 'directory')):
        raise ValueError('Invalid staging input identity.')
    root = sort._safe_directory(sort.staging_folder)
    original, target = root/name, root/managed
    files = record['payload_hashes']
    sort._validate_payload_manifest(files, case_sensitive=True)
    is_file = data['file']
    if type(is_file) is not bool or (is_file and set(files) != {name}):
        raise ValueError('Invalid staging intake inventory.')
    existing = sort.file_manifest(sort._safe_directory(target)) if os.path.lexists(target) else None
    if existing != files:
        if existing is not None and (not is_file or existing):
            raise ValueError('Staging intake destination is occupied or changed.')
        if original.is_symlink():
            raise ValueError('Staging input became a symbolic link.')
        if original.is_file():
            current = {name: sort.file_checksum(original).hex()}
        elif original.is_dir():
            current = sort.file_manifest(original)
        else:
            current = None
        if current != files or is_file != original.is_file():
            # Nothing was moved. The next enumeration sees exactly what is there now.
            if existing is not None:
                target.rmdir()
                sort._sync_directory(root)
            journal.unlink()
            sort._sync_directory(journal.parent)
            return None
        if is_file:
            sort._safe_directory(target, create=True)
            original.rename(target/name)
            sort._sync_directory(target)
        else:
            original.rename(target)
        sort._sync_directory(root)
        if sort.file_manifest(target) != files:
            raise ValueError('Staging input changed while moving it. The captured files were retained.')
    # A new drop can already occupy the old name after a completed rename.
    sort._sync_payload(target, files)
    sort._write_staging_provenance(managed, record)
    albums = stage.records()
    if name in albums:
        del albums[name]
        stage._save(albums)
    journal.unlink()
    sort._sync_directory(journal.parent)
    return managed


def capture(path, files, previous=None):
    token = uuid4().hex
    source = Path('stage-only-' + token)
    managed = sort.staging_import_name(source.name, 'directory')
    record = sort._staging_record(source, managed, 'directory', None, files)
    record.update(transaction_id=token, state='committed', staging_input=path.name, album_organization=True)
    if previous and previous['payload_hashes'] == files and len(previous['transactions']) == 1:
        # The old private source may outlive its Inbox name. Remember the
        # occurrence, never infer ownership later from a reused filename.
        record['previous_stage'] = previous['transactions']
    journal = _journal()
    sort._safe_directory(journal.parent, create=True)
    if os.path.lexists(journal):
        raise RuntimeError('Finish the previous staging intake before starting another.')
    sort._atomic_json(journal, dict(file=path.is_file(), record=record))
    return resume()


def active(staged, *, adopt_unmanaged):
    """Take inputs from live folders; original copies only substantiate these inputs."""
    import mixie_staging as stage
    import reviewing.session as reviews
    root = sort._safe_directory(sort.staging_folder)
    albums = stage.records()
    admitted = staged.live_sources
    present = set()
    checked = set()
    for path in sorted(root.iterdir()):
        if path.name.startswith('.') or path.is_symlink():
            continue
        loose = path.is_file() and path.suffix.lower() in stage.AUDIO
        if not loose and not path.is_dir():
            continue
        plan = albums.get(path.name)
        managed = not loose and sort.has_staging_record(path.name)
        if not (plan or managed or adopt_unmanaged):
            continue
        try:
            files = {path.name: sort.file_checksum(path).hex()} if loose else sort.file_manifest(path)
        except (OSError, ValueError, RuntimeError) as error:
            staged.defer(f'Cannot read staging input {path.name}: {error}')
            if plan:
                present.add(path.name)
            continue
        if not any(Path(n).suffix.lower() in stage.AUDIO for n in files):
            continue
        if plan is None and managed:
            try:
                record = sort.staging_provenance(path.name, verify_payload=False)
                if record and sort.delivery_folder(record) == path and files == record['payload_hashes']:
                    admitted.add(path.name)
                    continue
            except (OSError, ValueError, RuntimeError) as error:
                staged.defer(f'Staging receipt unavailable for {path.name}: {error}')
        if not adopt_unmanaged and not plan:
            continue
        if plan and not reviews.fresh.get() and any(
                files[leaf] != plan['payload_hashes'][leaf] for leaf in files.keys() & plan['payload_hashes'].keys()):
            # A stand-alone staging pass can run between review edits and Apply.
            # Keep those bytes at their current paths until a fresh ingest starts.
            present.add(path.name)
            continue
        if plan and files == plan['payload_hashes']:
            try:
                sources = {n:sort.staging_provenance(n, verify_payload=False) for n in plan['transactions']}
                if all(record and sort.delivery_folder(record).is_dir() and
                       staged.current_downloads.get(record['source_name'], n) == n and
                       (n in admitted or record['transaction_id'] == plan['transactions'][n])
                       for n,record in sources.items()):
                    present.add(path.name)
                    checked.add(path.name)
                    continue
            except (ValueError, OSError, RuntimeError):
                pass  # The files on disk supply a new, independent source identity.
        captured = capture(path, files, plan)
        if captured is None:
            staged.defer(f'Staging input changed while reading {path.name}. It can be retried.')
            continue
        admitted.add(captured)
        if plan:
            print(f'Reading the current tracks in {path.name} from disk.', flush=True)

    albums = stage.records()
    live = {}
    available = set(admitted)
    for name, plan in albums.items():
        if name in present:
            live[name] = plan
            available.update(plan['transactions'])
        elif stage.parked(plan) or set(plan['transactions']) <= admitted:
            live[name] = plan
    if live.keys() != albums.keys():
        stage._save(live)
    return live, available, checked


def shelve_published(staged, albums):
    """Move a raw staged input out of the browser only after its albums exist."""
    import mixie_staging as stage
    root = Path(sort.staging_folder)
    for name in sorted(staged.live_sources):
        raw = root/name
        if not raw.is_dir() or raw.is_symlink():
            continue
        record = sort.staging_provenance(name, verify_payload=False)
        if not record or not record.get('staging_input') or record.get('album_storage') == 'private':
            continue
        covered = set()
        for plan in albums.values():
            if plan['transactions'].get(name) != record['transaction_id'] or not (root/plan['import_name']).is_dir():
                continue
            for copies in plan['tracks'].values():
                covered.update(p for p in copies if p.startswith(name+'/'))
        required = {name+'/'+leaf for leaf in record['payload_hashes'] if Path(leaf).suffix.lower() in stage.AUDIO}
        if covered >= required and raw.stat().st_dev == sort.original_store(create=True).stat().st_dev:
            sort._atomic_json(stage._location().with_name('source-relocation.json'),
                              dict(name=name, transaction_id=record['transaction_id']))
            stage.resume_source_moves()
