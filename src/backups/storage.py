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
        'Protected originals': [root / 'Recovery'],
        'Inbox': [Path(sort.inbox_folder)],
        'Older backups and retests': [root / 'Originals', root / 'Retained',
                                      work / 'source-snapshots', work / 'library-snapshots',
                                      work / 'v1-rollback', root.parent / '.mixie-retest-sessions',
                                      work.parent / 'superseded-singles'],
    }
    sizes = {}
    for title, folders in areas.items():
        sizes[title] = sum(path.stat().st_size for directory in folders for path in layout._files(directory))
    sizes.update(staging_sizes())
    sizes['Available on backup drive'] = shutil.disk_usage(root if root.exists() else root.parent).free
    index = work.parent / 'album-index.json'
    verified = 'Run Backup Library to verify this location'
    if os.path.lexists(index) and library.is_dir():
        from backups.retention import identity
        if layout.read(index).get('location') == identity(library):
            verified = datetime.fromtimestamp(index.stat().st_mtime).strftime('%Y-%m-%d %H:%M')
    return dict(sizes=sizes, verified=verified, library=str(library))


def staging_sizes():
    from ingest import records
    totals = dict.fromkeys(('Active staging', 'Saved sources', 'Parked albums', 'Staging records',
                            'Other staging files'), 0)
    stage = Path(sort.staging_folder)
    media = records.media()
    control = records.root()
    drops = sort.original_store()
    for root in (stage, control):
        for path in layout._files(root):
            if any(path.is_relative_to(area) and path.relative_to(area).parts[0].startswith('.mixie-pending-')
                   for area in (root, media, drops)):
                category = 'Unfinished staging'
            elif path.is_relative_to(media):
                head = path.relative_to(media).parts[0]
                if head == 'original-drops':
                    category = 'Saved sources'
                elif head.startswith('archived-view-'):
                    category = 'Parked albums'
                elif path.parent == control and path.suffix in ('.json', '.sqlite3'):
                    category = 'Staging records'
                else:
                    category = 'Other staging files'
            elif root == stage:
                category = 'Active staging'
            else:
                category = 'Staging records'
            totals[category] = totals.get(category, 0) + path.stat().st_size
    return totals


def action(request, progress):
    from backups.migration import Migration, _safe_text
    mode = request['action']
    result = {}
    if mode in ('staging_preview', 'staging_apply'):
        import mixie
        from ingest import compact
        apply = mode == 'staging_apply'
        if apply and not request.get('token'):
            raise ValueError('Preview staging before cleaning it.')
        preview = compact.run(mixie, request['token'] if apply else None, progress)
        if apply:
            result.update(message='Staging cleanup complete. Library, backups and reviews unchanged.')
        else:
            result.update(message=preview.summary(), staging=True, token=preview.token,
                          eligible=preview.eligible, receipts=len(preview.receipts),
                          blocked=preview.blocked, can_compact=preview.can_apply)
    elif mode != 'space':
        migration = Migration(mode, request.get('token', ''), request.get('numbers', ()), progress).run()
        result['message'] = migration.summary
        if mode == 'preview':
            result.update(token=migration.token, eligible=migration.eligible,
                          can_finish=bool(migration.eligible or migration.changed_receipts),
                          tracks=[(_safe_text(t.name), t.size, t.sha[:10]) for t in migration.tracks])
    return dict(**result, **space())
