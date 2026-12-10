"""MIXIE terminal presentation; works without TTY features or GUI packages."""
import os
import shutil
import sys
from pathlib import Path
from collections import defaultdict
import re

import mixie_config
import mixie_events
import select


def _ansi(hex_color):
    return "38;2;" + ";".join(str(int(hex_color[pos:pos + 2], 16)) for pos in (1, 3, 5))


COLORS = {name: _ansi(value) for name, value in mixie_config.load()['theme'].items()}


def review_prompt_with_timeout(message, *, seconds, reader=input, stdin=None, writer=print):
    """Timeout only on an interactive terminal; redirected input stays scriptable."""
    if stdin is None:
        stdin = sys.stdin
    if not getattr(stdin, 'isatty', lambda: False)():
        return reader(message)
    writer(f'  (Automatically postpones after {seconds} seconds without input.)')
    sys.stdout.write(message)
    sys.stdout.flush()
    try:
        ready, _, _ = select.select([stdin], [], [], seconds)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'Cannot safely monitor interactive review prompt: {exc}') from exc
    if not ready:
        writer('\n  Review postponed due to inactivity.')
        return ''
    return stdin.readline()



def color(value, tone, *, stream=None):
    text = str(value)
    if stream is None:
        stream = sys.stdout
    if not getattr(stream, "isatty", lambda: False)() or "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return text
    return f"\x1b[{COLORS[tone]}m{text}\x1b[0m"


def _safe(value):
    """Prevent untrusted album titles and file names from injecting terminal controls."""
    return "".join(char if 32 <= ord(char) < 127 or ord(char) >= 160 else "?" for char in str(value))


def publish_album_snapshot(album):
    """Expose source tags before matching; no claim of provider verification."""
    if mixie_events.enabled():
        snapshot = mixie_events.album_snapshot(album)
        if '_cover_thumbnail' not in album:
            try:
                import mixie
                import mixie_artwork
                album['_cover_thumbnail'] = mixie_artwork.stage_thumbnail(album, mixie.album_asset_root(album))
            except (OSError, ValueError, RuntimeError):
                album['_cover_thumbnail'] = None
        if album['_cover_thumbnail']:
            snapshot['cover_preview'] = album['_cover_thumbnail']
        mixie_events.emit('album_start', **snapshot)


def publish_album_result(album, status, *, reason=''):
    if mixie_events.enabled():
        mixie_events.emit('album_result', album_id=mixie_events.album_key(album),
                          status=status, reason=str(reason))


def header(title, subtitle=None):
    print("\n" + color("═" * 40, "header"))
    print(color("  M.I.X.I.E.  ", "accent") + color(_safe(title), "header"))
    if subtitle:
        print(color("  " + _safe(subtitle), "muted"))
    print(color("═" * 40, "header"))


def _row(audit, metadata, index, *, stream=None):
    details = audit.get("details") or {}
    title = details.get("title") or next(iter(metadata.get("title") or ()), Path(audit["path"]).stem)
    artist = details.get("artist-credit-phrase") or next(iter(metadata.get("artist") or ()), "Unknown artist")
    label = f"{index:02}. {_safe(title)} — {_safe(artist)}"
    columns = max(42, min(110, shutil.get_terminal_size((86, 20)).columns))
    width = columns - 21
    if len(label) > width:
        label = label[:max(1, width - 1)] + "…"
    status = audit.get("status")
    if status == "preliminary_match":
        indicator = color("MATCHED", "success", stream=stream)
    elif status in ("invalid_audio", "inspection_error", "audit_error"):
        indicator = color("ERROR", "error", stream=stream)
    else:
        indicator = color("AWAITING ALBUM CONTEXT", "muted", stream=stream)
    return label.ljust(width) + "  " + indicator


def track_summary(audits, tracks, *, tag_service):
    """Stable, readable album results when no live callback was available."""
    info = {Path(row["path"]).resolve(): row for row in tracks}
    ordered = sorted(audits, key=lambda audit: (
        tag_service.parse_disc_number(info.get(Path(audit["path"]).resolve(), {}).get("disc_number", ()))[0] or 1,
        int(tag_service.parse_track_number(info.get(Path(audit["path"]).resolve(), {}).get("track_number", ()))[0] or 9999),
        str(audit["path"])))
    for index, audit in enumerate(ordered, 1):
        row = info.get(Path(audit["path"]).resolve(), {})
        mixie_events.emit('track_status', id=mixie_events.track_key(audit['path']),
                          state='candidate_match' if audit.get('status') == 'preliminary_match'
                          else audit.get('status') if audit.get('status') in ('invalid_audio','inspection_error','audit_error')
                          else 'awaiting_context', title=(audit.get('details') or {}).get('title') or '',
                          artist=(audit.get('details') or {}).get('artist-credit-phrase') or '')
        print(_row(audit, row, index))


def scan_event(phase, index, total, path, result=None, *, metadata=None, stream=None, events_only=False):
    """Real per-track events, not an estimated percentage or timer animation."""
    out = stream or sys.stdout
    tty = getattr(out, "isatty", lambda: False)() and "NO_COLOR" not in os.environ
    if phase == "start":
        mixie_events.emit('track_status', id=mixie_events.track_key(path), state='scanning',
                          index=index, total=total, filename=Path(path).name)
        if events_only:
            return
        if tty and index == 1:
            message = f"  Scanning track {index}/{total}: {_safe(Path(path).name)}"
            out.write("\r\x1b[2K" + color(message[:100], "accent", stream=out))
            out.flush()
        elif index == 1:
            print(f"  Scanning {total} tracks, one at a time...", file=out, flush=True)
        return
    if result is not None:
        state = ('candidate_match' if result.get('status') == 'preliminary_match'
                 else 'error' if result.get('status') in ('invalid_audio', 'inspection_error', 'audit_error')
                 else 'awaiting_context')
        mixie_events.emit('track_status', id=mixie_events.track_key(path), state=state,
                          index=index, total=total, filename=Path(path).name,
                          title=(result.get('details') or {}).get('title') or '',
                          artist=(result.get('details') or {}).get('artist-credit-phrase') or '')
    if events_only:
        return
    if tty:
        out.write("\r\x1b[2K")
    print(_row(result, metadata or {}, index, stream=out), file=out, flush=True)
    if result and result.get("status") == "preliminary_match":
        from mixie_cue import file_key, name_key
        details = result.get("details") or {}
        title = details.get("title")
        if title and name_key(title) != file_key(Path(path).stem):
            print(f"    Source file: {_safe(Path(path).name)} | Fingerprint: {_safe(title)}", file=out, flush=True)
    # Progress is the proportion of actual completed per-track audits.
    if tty:
        columns = max(10, min(28, shutil.get_terminal_size((86, 20)).columns - 25))
        filled = round(columns * index / total)
        bar = "━" * filled + "─" * (columns - filled)
        out.write(color(f"  ┃{bar}┃ {index}/{total}\r", "gold", stream=out))
        if index == total:
            out.write("\x1b[2K\n")
        out.flush()


def pass_status(number, label):
    """Report an actual process boundary, not invented completion progress."""
    _finish_edition_progress()
    mixie_events.emit('pass', number=number, label=str(label))
    print(color(f"  PASS {number}/4 — {_safe(label)}", "header"), flush=True)


def _raw(row, field):
    values = row.get(field) or ()
    if isinstance(values, (tuple, list)):
        return str(values[0]) if len(values) == 1 else " / ".join(map(str, values)) if values else "[missing]"
    return str(values) if values else "[missing]"


def _change_line(filename, field, previous, current, *, status="PROPOSED"):
    # Both old and new values may originate in untrusted audio tags.
    print(f"    {_safe(filename)} [{_safe(field)}] " +
          color(_safe(previous), "error") + " → " + color(_safe(current), "success") +
          "  " + color(status, "success" if status == "VERIFIED" else "warning"), flush=True)


FIELD_LABELS = {
    'album': 'Album', 'album_artist': 'Album Artist', 'title': 'Title',
    'artist': 'Artist', 'date': 'Date', 'genre': 'Genre',
    'track_number': 'Track Number', 'track_total': 'Track Total',
    'disc_number': 'Disc Number', 'disc_total': 'Disc Total',
}


def _metadata_grouped(changes, *, status, artist=None, album=None):
    """Readable per-track summary; never changes the underlying evidence."""
    groups = defaultdict(list)
    for filename, field, old, new in changes:
        groups[str(filename)].append((field, old, new))
    if artist or album:
        print(color('  ' + _safe(artist or 'Unknown artist') + ' | ' +
                    _safe(album or 'Unknown album'), 'header'))
    shown = 0
    # Limit by TRACK, not by individual fields, to avoid truncated track groups.
    max_tracks = len(groups) if os.environ.get('MIXIE_VERBOSE') == '1' else 6
    for filename, fields in groups.items():
        if shown >= max_tracks:
            break
        shown += 1
        label = str(filename)
        prefix = f'{artist} - {album} - ' if artist and album else None
        if prefix and label.casefold().startswith(prefix.casefold()):
            label = label[len(prefix):]
        match = re.match(r'^(\d{1,2})[ ._-]+(.+)$', label)
        if match:
            label = f'{int(match.group(1)):02}. {match.group(2)}'
        print(color('    ' + _safe(label) + ':', 'accent'))
        for field, old, new in fields:
            print('      ' + _safe(FIELD_LABELS.get(field, field.replace('_', ' ').title())) +
                  ': ' + color(_safe(old), 'error') + ' → ' +
                  color(_safe(new), 'success'))
        print(color('      Status: ' + status,
                    'success' if status == 'VERIFIED' else 'warning'))
    if shown < len(groups):
        hidden = sum(len(fields) for fields in list(groups.values())[shown:])
        print(color(f'  ...and {len(groups)-shown} more tracks ({hidden} changes). '
                    'Set MIXIE_VERBOSE=1 for all.', 'muted'))


def show_proposed_changes(tracks, identities, proposals, edits, *, tag_service=None,
                          album=None, artist=None):
    """Preview differences; never claim proposals are already applied."""
    rows = {str(Path(row["path"]).resolve()): row for row in tracks}
    changes = {}
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        key = str(Path(proposal.get("path", "")).resolve())
        field = proposal.get("field")
        if key in rows and field in ("album", "album_artist", "title", "artist", "date", "genre", "track_number", "track_total", "disc_number", "disc_total"):
            changes[(key, field)] = str(proposal.get("value", ""))
    for path, identity in identities.items():
        if path not in rows:
            continue
        for field in ("title", "artist"):
            if isinstance(identity.get(field), str):
                changes[(path, field)] = identity[field]
    for path in rows:
        fields = dict(edits.get("album") or {})
        fields.update(edits.get("tracks", {}).get(path, {}))
        for field in ("album", "album_artist", "artist", "title"):
            if field in fields:
                changes[(path, field)] = str(fields[field])
    actual = [(path, field, _raw(rows[path], field), value)
              for (path, field), value in changes.items()
              if value and _raw(rows[path], field) != value]
    mixie_events.emit('tag_changes', status='proposed', changes=[
        {'id': mixie_events.track_key(path), 'filename': Path(path).name,
         'field': field, 'old': old, 'new': new}
        for path, field, old, new in actual
    ])
    print(color(f"  Proposed metadata changes: {len(actual)}", "accent"))
    _metadata_grouped([(Path(path).name, field, old, new)
                       for path, field, old, new in actual],
                      status='PROPOSED', artist=artist, album=album)


def collect_verified_changes(tracks, copies, *, tag_service):
    """Read the actual working-copy tags after writes and re-open verification."""
    by_path = {Path(row["path"]).resolve(): row for row in tracks}
    changes = []
    for source, target in copies.items():
        before = by_path.get(Path(source).resolve())
        after = tag_service.read_track_metadata(target)
        if before is None or after is None:
            raise RuntimeError("Cannot compare verified working-copy tags.")
        for field in ("album", "album_artist", "title", "artist", "date", "genre", "track_number", "track_total", "disc_number", "disc_total"):
            old, new = _raw(before, field), _raw(after, field)
            if old != new:
                changes.append((Path(source).name, field, old, new))
    return changes


def show_verified_changes(tracks, copies, *, tag_service):
    """Capture a verified working-copy change snapshot for later display."""
    return collect_verified_changes(tracks, copies, tag_service=tag_service)


def show_confirmed_changes(changes, *, artist=None, album=None):
    """Display only after the caller confirms library publication succeeded."""
    # This is called only after the verified library publication receipt.
    mixie_events.emit('tag_changes', status='library_verified', changes=[
        {'filename': str(filename), 'field': field, 'old': old, 'new': new}
        for filename, field, old, new in changes
    ])
    print(color(f"  Metadata changes verified: {len(changes)}", "success"))
    _metadata_grouped(changes, status='VERIFIED', artist=artist, album=album)


_edition_progress_active = False


def _finish_edition_progress():
    global _edition_progress_active
    if _edition_progress_active:
        sys.stdout.write('\n')
        sys.stdout.flush()
        _edition_progress_active = False


def album_stage(label, index=None, total=None):
    global _edition_progress_active
    if index is None or total is None:
        _finish_edition_progress()
        mixie_events.emit('stage', label=str(label))
        print(color("  " + _safe(label), "accent"), flush=True)
        return
    if total <= 0 or index <= 0 or index > total:
        raise ValueError('Invalid edition progress numbers.')
    mixie_events.emit('stage', label=str(label), index=index, total=total)
    stream = sys.stdout
    tty = (getattr(stream, 'isatty', lambda: False)()
           and os.environ.get('TERM') != 'dumb')
    if not tty:
        if index in (1, total) or index % 10 == 0:
            print(f"  {_safe(label)} {index}/{total}", flush=True)
        return
    width = max(10, min(28, shutil.get_terminal_size((94, 20)).columns - 45))
    filled = min(width, width * index // total)
    progress = ('  ' + color('┃' + '█' * filled + '░' * (width-filled) + '┃', 'gold')
                + f' {index}/{total}  ' + color(_safe(label), 'muted'))
    stream.write('\r\x1b[2K' + progress)
    stream.flush()
    _edition_progress_active = True
    if index == total:
        _finish_edition_progress()


def final_status(count, reason=None):
    _finish_edition_progress()
    if reason:
        mixie_events.emit('album_plan', status='needs_review', reason=str(reason))
        print(color(f"  Album pending: {_safe(reason)}", "warning"))
    else:
        mixie_events.emit('album_plan', status='plan_verified', count=count)
        print(color(f"  Album plan verified: {count} tracks", "success"))


# A single presentation entry point keeps the interactive terminal consistent.
# The upcoming GUI can subscribe to operation events rather than scraping print.
import builtins
from contextlib import contextmanager, redirect_stdout
import re
import tempfile


def themed_print(*values, **kwargs):
    """Style headings, menu entries, and status lines; retain plain redirected logs."""
    if len(values) != 1 or kwargs.get("file") is not None:
        return builtins.print(*values, **kwargs)
    value = str(values[0])
    trimmed = value.lstrip("\n ")
    if trimmed.startswith(("===", "══", "---", "—", "M.I.X.I.E.")):
        tone = "header"
    elif re.match(r"(?:[0-9]+|[A-Z])\. ", trimmed) or trimmed.startswith("0. "):
        tone = "accent"
    elif any(text in trimmed.casefold() for text in ("not ready", "needs review", "missing:", "not imported", "warning:", "deferred:", "blocked:")):
        tone = "warning"
    elif any(text in trimmed.casefold() for text in ("successfully", "verified:", "imported and verified", "applied and verified", "saved.", "complete:")):
        tone = "success"
    else:
        return builtins.print(*values, **kwargs)
    return builtins.print(color(value, tone), **kwargs)


def themed_input(message=""):
    return builtins.input(color(message, "accent"))


@contextmanager
def compact_operation(label, *, root):
    """Save verbose operation output to a private log; show honest phase boundaries.

    Does not replace checks, swallow exceptions, or claim success after failure.
    MIXIE_VERBOSE=1 keeps the original full output for diagnostics.
    """
    if os.environ.get("MIXIE_VERBOSE") == "1":
        print(color("  " + _safe(label) + "...", "accent"), flush=True)
        yield
        return
    folder = Path(root).resolve() / ".mixie_logs"
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise ValueError("Unsafe operation log directory; no operation was started.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("Unsafe operation log directory.")
    from mixie_review_session import logfile
    if logfile.get() is not None:
        stream = getattr(sys.stdout, 'stream', None)
        if stream is None:
            yield
            return
        print(color("  " + _safe(label) + "…", "accent"), flush=True)
        start = stream.tell()
        finished = False
        try:
            with redirect_stdout(stream):
                yield
            finished = True
        finally:
            stream.flush()
            end = stream.tell()
            with logfile.get().open(encoding='utf-8') as details:
                details.seek(start)
                notices = []
                while details.tell() < end:
                    line = details.readline()
                    if not line:
                        break
                    if line.lstrip().startswith(('Import deferred:', 'Unsupported Inbox item:', 'Album staging deferred', 'Cleanup blocked:')):
                        notices.append(line.rstrip())
            for notice in notices:
                print(notice, flush=True)
            status = " complete" if finished else " stopped; see diagnostic log"
            print(color("  " + _safe(label) + status, "success" if finished else "warning"), flush=True)
            print(color("  Run details: " + str(logfile.get()), "muted"), flush=True)
        return
    descriptor, filename = tempfile.mkstemp(prefix="operation-", suffix=".log", dir=folder)
    completed = False
    print(color("  " + _safe(label) + "...", "accent"), flush=True)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as log:
            with redirect_stdout(log):
                yield
        completed = True
    finally:
        if completed:
            print(color("  " + _safe(label) + " complete", "success"), flush=True)
        else:
            print(color("  " + _safe(label) + " stopped; see diagnostic log", "warning"), flush=True)
        # Some staging helpers report per-item deferrals instead of raising.
        # Never make those failures disappear from the user's concise summary.
        try:
            with open(filename, encoding="utf-8") as recorded:
                noteworthy = sum(line.lstrip().startswith(("Import deferred:", "Unsupported Inbox item:",
                                                            "Skipping symbolic link:", "Cleanup blocked:"))
                                 for line in recorded)
            if noteworthy:
                print(color(f"  Attention: {noteworthy} item(s) deferred or blocked. Recovery/reconciliation may be required; see details", "warning"), flush=True)
        except OSError:
            print(color("  Diagnostic log unavailable; check operation results carefully", "warning"), flush=True)
        print(color("  Details: " + filename, "muted"), flush=True)
