"""OMNIWOLF album presentation, independent of ingest or Textual widgets.

Presentation-only: no permission to verify, change, import, or delete music.
The colours are visual hints; text always states the precise evidence level.
"""
from __future__ import annotations

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

FIELD_LABELS = (
    ('album', 'ALBUM'), ('album_artist', 'ALBUM ARTIST'),
    ('date', 'RELEASE DATE'), ('genre', 'GENRE'),
    ('track_total', 'TRACK TOTAL'), ('disc_total', 'DISC TOTAL'),
)
DISPLAY_FIELDS = dict(FIELD_LABELS)
DEFAULT_COLORS = {
    'header': '#a47de3', 'accent': '#44e8f2', 'gold': '#dcb150',
    'success': '#60d4a0', 'warning': '#dfb45e', 'error': '#ff7187',
    'muted': '#89a0b2',
}


def _safe(value, *, limit=350):
    """Avoid control chars and allow literal names without Rich markup parsing."""
    value = str(value if value is not None else '')
    return ''.join(c if c.isprintable() else ' ' for c in value)[:limit]


def _pal(palette):
    return {**DEFAULT_COLORS, **(palette or {})}


def _state(raw, *, track=False):
    """Readable label, semantic tone. A matched fingerprint is not album proof."""
    states = {
        'queued': ('WAITING', 'muted'),
        'fingerprinted': ('FINGERPRINTED', 'accent'),
        'awaiting_apply': ('APPROVED · READY TO APPLY', 'warning'),
        'cleanup_pending': ('IMPORTED · CLEANUP PENDING', 'warning'),
        'scanning': ('SCANNING', 'accent'),
        'candidate_match': ('MATCHED · PRELIM', 'success'),
        'awaiting_context': ('AWAITING ALBUM CONTEXT', 'muted'),
        'needs_review': ('NEEDS REVIEW', 'warning'),
        'proposed': ('PROPOSED', 'accent'),
        'plan_verified': ('PLAN VERIFIED', 'accent'),
        'library_verified': ('LIBRARY VERIFIED', 'success'),
        'already_imported': ('PREVIOUSLY IMPORTED', 'success'),
        'archive_pending': ('ARCHIVE PENDING', 'warning'),
        'completed': ('COMPLETED', 'success'),
        'previously_archived': ('PREVIOUSLY ARCHIVED', 'success'),
        'verified': ('VERIFIED', 'success'),
        'error': ('ERROR', 'error'),
        'blocked': ('BLOCKED', 'error'),
        'invalid_audio': ('INVALID AUDIO', 'error'),
        'inspection_error': ('INSPECTION ERROR', 'error'),
        'audit_error': ('AUDIT ERROR', 'error'),
    }
    if raw in states:
        return states[raw]
    if not raw:
        return ('WAITING', 'muted') if track else ('IN PROGRESS', 'accent')
    return (_safe(str(raw).replace('_', ' ').upper(), limit=46), 'warning')


def _last_change(track, field):
    return next((c for c in reversed(track.get('changes') or [])
                 if c.get('field') == field), None)


def album_fields(record):
    """Effective current album tags and their original source, with mixed values honest."""
    tracks = record.get('tracks') or []
    values = []
    for field, label in FIELD_LABELS:
        effective, originals, statuses = [], [], []
        for track in tracks:
            original = _safe((track.get('tags') or {}).get(field))
            change = _last_change(track, field)
            effective.append(_safe(change.get('new')) if change else original)
            originals.append(original)
            if change:
                statuses.append(str(change.get('status') or 'proposed'))
        if effective:
            consensus = effective[0] if len(set(effective)) == 1 else 'Mixed across tracks'
            original = originals[0] if len(set(originals)) == 1 else 'Mixed across tracks'
        else:
            consensus = _safe((record.get('tags') or {}).get(field))
            original = consensus
        changed = bool(statuses) and (consensus != original or len(statuses) > 1)
        if statuses and len(statuses) == len(tracks) and all(x == 'library_verified' for x in statuses):
            status = 'library_verified'
        elif statuses:
            status = 'proposed'
        else:
            status = 'original'
        values.append({'field': field, 'label': label, 'value': consensus,
                       'original': original, 'changed': changed, 'status': status})
    return values


def _badge(raw, palette, *, track=False):
    label, role = _state(raw, track=track)
    color = palette[role]
    mark = '●' if role == 'success' else '◆' if role == 'warning' else '■' if role == 'error' else '◌'
    return Text(f'{mark} {label}', style=f'bold {color}')


def render_album(record, palette=None, *, include_heading=True, compact_tracks=False):
    """Rich renderables for Textual RichLog.write; no ANSI or Rich markup in data."""
    p = _pal(palette)
    pieces = []
    state = str(record.get('state') or 'scanning')
    heading = Text()
    heading.append_text(_badge(state, p))
    heading.append('    ')
    heading.append(_safe(record.get('album') or 'Unknown album', limit=180), style='bold #e8e1f4')
    details = []
    if record.get('pass'):
        details.append(_safe(record['pass'], limit=220))
    if record.get('stage'):
        details.append(_safe(record['stage'], limit=220))
    summary = [heading]
    if details:
        summary.append(Text('  ·  '.join(details), style=p['gold']))
    if record.get('reason'):
        reason = Text('REVIEW NOTE  ', style=f'bold {p["warning"]}')
        reason.append(_safe(record['reason'], limit=500), style='#c9bdce')
        summary.append(reason)
    if include_heading:
        pieces.append(Panel(Group(*summary), title='[bold #44e8f2]M.I.X.I.E. / ACTIVE ALBUM[/]',
                            title_align='left', border_style=p['header'], box=box.ROUNDED,
                            padding=(0, 1)))
    else:
        # The album toggle is the only album heading in the single live stream.
        if details:
            pieces.append(Text('  ·  '.join(details), style=p['gold']))
        if record.get('reason'):
            reason = Text('REVIEW NOTE  ', style=f'bold {p["warning"]}')
            reason.append(_safe(record['reason'], limit=500), style='#c9bdce')
            pieces.append(reason)

    fields = Table.grid(expand=True, padding=(0, 1))
    fields.add_column(ratio=1)
    fields.add_column(ratio=1)
    values = {item['field']: item for item in album_fields(record)}

    def cell(field):
        item = values[field]
        status = item['status']
        tone = {'proposed': 'accent', 'library_verified': 'success'}.get(status, 'muted')
        block = Text(item['label'] + '\n', style=p['accent'])
        block.append(item['value'] or 'Not supplied', style=p[tone])
        if item['changed'] and item['original'] and item['original'] != item['value']:
            block.append('\n↳ Previously: ' + item['original'], style=p['muted'])
        if status == 'library_verified':
            block.append('   ✓ VERIFIED TAG', style=p['success'])
        elif status == 'proposed':
            block.append('   ◇ PROPOSED', style=p['gold'])
        return block

    for left, right in (('album', 'album_artist'), ('track_total', 'date'), ('genre', 'disc_total')):
        fields.add_row(cell(left), cell(right))
    top = Table.grid(expand=True)
    if record.get('cover') is not None:
        top.add_column(width=21)
    top.add_column(ratio=1)
    top.add_row(*([record['cover'], fields] if record.get('cover') is not None else [fields]))
    pieces.append(Panel(top, title=f'[bold {p["accent"]}]ALBUM METADATA[/]', title_align='left',
                        border_style='#334962', box=box.SQUARE, padding=(0, 1)))
    for reason in record.get('duplicates', ()):
        pieces.append(Text('Grouped copies · ' + _safe(reason), style=p['gold']))

    tracks = record.get('tracks') or []
    table = Table.grid(expand=True, padding=(0, 1))
    table.add_column(width=4, no_wrap=True)
    table.add_column(ratio=1, overflow='fold')
    table.add_column(width=23, no_wrap=True, justify='right')
    active = next((i for i, t in enumerate(tracks) if t.get('id') == record.get('active_track')), 0)
    first = max(0, min(active - 2, len(tracks) - 5)) if compact_tracks else 0
    visible = tracks[first:first+5] if compact_tracks else tracks
    for index, track in enumerate(visible, first + 1):
        tags = track.get('tags') or {}
        candidate = track.get('candidate') or {}
        # Source title remains the identity shown until independently verified.
        title = _safe(tags.get('title') or track.get('filename') or 'Unknown track', limit=150)
        artist = _safe(tags.get('artist') or '', limit=100)
        line = Text(title, style='bold #e8e1f4')
        if artist:
            line.append('  /  ', style=p['muted'])
            line.append(artist, style=p['muted'])
        table.add_row(Text(f'{index:02d}', style=p['gold']), line,
                      _badge(track.get('state'), p, track=True))
        if track.get('state') == 'candidate_match':
            suggested = _safe(candidate.get('title'))
            if suggested and suggested.casefold() != title.casefold():
                line = Text('Fingerprint suggests: ', style=p['muted'])
                line.append(suggested, style=p['accent'])
                table.add_row(Text(''), line, Text('CANDIDATE ONLY', style=p['muted']))
        for change in track.get('changes') or []:
            field = str(change.get('field') or 'Metadata').replace('_', ' ').title()
            old = _safe(change.get('old') or 'Not supplied', limit=110)
            new = _safe(change.get('new') or 'Not supplied', limit=110)
            status = str(change.get('status') or 'proposed')
            verified = status == 'library_verified'
            change_line = Text('↳ ' + field + '  ', style=p['muted'])
            change_line.append(old, style=p['muted'])
            change_line.append(' → ', style=p['gold'])
            change_line.append(new, style=p['success'] if verified else p['accent'])
            table.add_row(Text(''), change_line,
                          Text('✓ APPLIED / VERIFIED' if verified else '◇ PROPOSED',
                               style=p['success'] if verified else p['gold']))
    if not tracks:
        table.add_row(Text(''), Text('Waiting for track inventory…', style=p['muted']), Text(''))
    pieces.append(Panel(table, title=f'[bold {p["accent"]}]TRACK INSPECTION / {len(tracks):02d}[/]',
                        title_align='left', border_style='#334962', box=box.SQUARE,
                        subtitle='Matched = fingerprint candidate, not a verified album release',
                        subtitle_align='left', padding=(0, 1)))
    for change in record.get('unassigned_changes') or []:
        warning = Text('Unassigned change: ', style=p['warning'])
        warning.append(_safe(change, limit=500), style=p['muted'])
        pieces.append(warning)
    return pieces


def format_album_report(record):
    """Plain text copy/paste report; never leaks raw terminal output of next album."""
    status, _ = _state(str(record.get('state') or 'scanning'))
    lines = ['M.I.X.I.E.  /  OMNIWOLF  /  ALBUM REPORT',
             '═' * 58,
             'ALBUM   ' + _safe(record.get('album') or 'Unknown album'),
             'STATUS  ' + status]
    stage = '  ·  '.join(x for x in (_safe(record.get('pass')), _safe(record.get('stage'))) if x)
    if stage:
        lines.append('STAGE   ' + stage)
    if record.get('reason'):
        lines.append('REASON  ' + _safe(record['reason'], limit=1000))
    lines.extend(['', 'ALBUM METADATA', '─' * 58])
    for item in album_fields(record):
        description = item['value'] or 'Not supplied'
        if item['status'] == 'proposed':
            description += '  [PROPOSED]'
        elif item['status'] == 'library_verified':
            description += '  [VERIFIED TAG]'
        lines.append(f"{item['label']:<15} {description}")
        if item['changed'] and item['original'] and item['original'] != item['value']:
            lines.append(' ' * 15 + '↳ Previously: ' + item['original'])
    tracks = record.get('tracks') or []
    lines.extend(['', f'TRACK INSPECTION  /  {len(tracks)}', '─' * 58])
    for index, track in enumerate(tracks, 1):
        tags = track.get('tags') or {}
        title = _safe(tags.get('title') or track.get('filename') or 'Unknown track')
        status, _ = _state(str(track.get('state') or 'queued'), track=True)
        lines.append(f'{index:02d}  {title}  |  {status}')
        candidate = track.get('candidate') or {}
        if candidate.get('title') and str(candidate['title']).casefold() != title.casefold():
            lines.append('    ↳ Fingerprint candidate: ' + _safe(candidate['title']))
        for change in track.get('changes') or []:
            field = str(change.get('field') or 'metadata').replace('_', ' ').title()
            marker = ('VERIFIED TAG' if change.get('status') == 'library_verified' else 'PROPOSED')
            lines.append('    ↳ ' + field + ': ' + _safe(change.get('old') or 'Not supplied')
                         + ' → ' + _safe(change.get('new') or 'Not supplied')
                         + '  [' + marker + ']')
    if record.get('lines'):
        lines.extend(['', 'ALBUM TERMINAL DETAIL', '─' * 58])
        lines.extend(_safe(line, limit=len(str(line))) for line in record['lines'])
    lines.append('')
    return '\n'.join(lines)
