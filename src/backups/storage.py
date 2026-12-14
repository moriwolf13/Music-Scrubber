"""Storage totals for the configured installation. No hashing on Settings open."""
from datetime import datetime
import os
from pathlib import Path
import shutil

import archive
import mixie_archive_layout as layout
import sort


def space():
    root = Path(archive.backup_folder)
    work = layout.state(root)
    library = Path(sort.music_library_folder)
    areas = {
        'Music Library': [library],
        'Album ZIPs': [root / 'Library'],
        'Device backups': [root / 'Devices'],
        'Inbox and staging': [Path(sort.inbox_folder), Path(sort.staging_folder),
                              root.parent / '.staging-provenance'],
        'Older backups and retests': [root / 'Originals', root / 'Retained',
                                      work / 'source-snapshots', work / 'library-snapshots',
                                      work / 'v1-rollback', root.parent / '.mixie-retest-sessions',
                                      work.parent / 'superseded-singles'],
    }
    sizes = {}
    for title, folders in areas.items():
        sizes[title] = sum(path.stat().st_size for directory in folders for path in layout._files(directory))
    sizes['Available on backup drive'] = shutil.disk_usage(root if root.exists() else root.parent).free
    index = work.parent / 'album-index.json'
    verified = 'Run Backup Library to verify this location'
    if os.path.lexists(index) and library.is_dir():
        from backups.retention import identity
        if layout.read(index).get('location') == identity(library):
            verified = datetime.fromtimestamp(index.stat().st_mtime).strftime('%Y-%m-%d %H:%M')
    return dict(sizes=sizes, verified=verified, library=str(library))


def action(request, progress):
    from backups.migration import Migration, _safe_text
    mode = request['action']
    result = {}
    if mode != 'space':
        migration = Migration(mode, request.get('token', ''), request.get('numbers', ()), progress).run()
        result['message'] = migration.summary
        if mode == 'preview':
            result.update(token=migration.token, eligible=migration.eligible,
                          can_finish=bool(migration.eligible or migration.changed_receipts),
                          tracks=[(_safe_text(t.name), t.size, t.sha[:10]) for t in migration.tracks])
    return dict(**result, **space())
