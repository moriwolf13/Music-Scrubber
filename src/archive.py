"""Backup root and compatibility errors for scripts written for older MIXIE versions."""
import constants
import tag

backup_folder = tag.script_folder / constants.backup_folder_name


def file_hash(path):
    import sort
    return sort.file_checksum(path).hex()


def snapshot_files(folder):
    import sort
    return sort.file_manifest(folder)


def _backup_root():
    import sort
    return sort._safe_directory(backup_folder, create=True)


def _operational_backup(kind):
    """Resolve a historical snapshot referenced by an existing receipt, read-only."""
    import mixie_archive_layout as layout
    root = _backup_root()
    return layout.ops(root, kind) if layout.active(root) else root


def backup_staged_import(album):
    raise RuntimeError('Staged downloads are no longer archived.')


def update_original_downloads_archive():
    raise RuntimeError('Original downloads are no longer archived.')


def create_verified_zip(source_folder, label):
    raise RuntimeError('Whole-library snapshots have been retired. Use mixie.py --backup-library.')
