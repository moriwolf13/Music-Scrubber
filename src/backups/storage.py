"""Storage totals for the configured installation. No hashing on Settings open."""
from datetime import datetime
import os
from pathlib import Path
import shutil

import archive
import mixie_archive_layout as layout
import sort


def history_sizes():
    """Inventory local history without opening a ZIP or following paths from sessions."""
    base = Path(archive.backup_folder).parent
    state = layout.state(archive.backup_folder).parent
    categories = {
        ('archive-v2', 'library-snapshots'): 'Library snapshots',
        ('archive-v2', 'source-snapshots'): 'Source snapshots',
        ('archive-v2', 'v1-rollback'): 'Archive rollback',
    }
    totals = dict.fromkeys((*categories.values(), 'Retest sessions', 'Other app state'), 0)
    for path in layout._files(state):
        parts = path.relative_to(state).parts
        if parts[0] == 'ingest':
            continue  # Already included in staging_sizes().
        category = categories.get(parts[:2], 'Other app state')
        if parts[0] == 'superseded-singles':
            category = 'Earlier singles'
        totals[category] = totals.get(category, 0) + path.stat().st_size
    for path in layout._files(base / '.mixie-retest-sessions'):
        totals['Retest sessions'] += path.stat().st_size
    return totals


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
        'Older backup ZIPs': [root / 'Originals', root / 'Retained'],
    }
    sizes = {}
    for title, folders in areas.items():
        sizes[title] = sum(path.stat().st_size for directory in folders for path in layout._files(directory))
    sizes.update(staging_sizes())
    sizes.update(history_sizes())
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
        keep = request.get('keep_extras') is True
        preview = compact.run(mixie, request['token'] if apply else None, progress, keep_extras=keep)
        if apply:
            message = 'Staging cleanup complete. Library, existing backups and reviews unchanged.'
            if preview.extras:
                message += ' Preserved extras in .backups/Recovery/Extras.'
            result.update(message=message)
        else:
            result.update(message=preview.summary(), staging=True, token=preview.token,
                          keep_extras=keep, extra_count=preview.extra_count, extra_bytes=preview.extra_bytes,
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
