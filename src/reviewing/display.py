"""Read-only view of an album and its editable decisions in the Deck Review screen."""
from collections import Counter
from io import BytesIO
from pathlib import Path
import subprocess

from PIL import Image, ImageOps
from mutagen import MutagenError
from media.streams import open_audio as File
from rich.text import Text

import mixie_artwork as art
import reviewing.edition as editions
import mixie_recording_tags as labels
from mixie_versions import compilation_credit
import reviewing.decisions as ui
import review
import tag

ALBUM = (('album','Album name'),('album_artist','Album artist'),('track_total','Track total'),
         ('date','Release date'),('genre','Genre'),('disc_total','Disc total'))
TRACK = (('title','Title'),('artist','Track artist'),('track_number','Track number'),('disc_number','Disc number'))
ABSENT = ('Not set','Varies by track','Multiple values','Not confirmed')


def text_value(row, key):
    values = row.get(key) or ()
    if key in ('track_total','disc_total'):
        values = sorted((tag.get_track_totals if key=='track_total' else tag.get_disc_totals)(row))
    if key in ('track_number','disc_number'):
        number, _ = (tag.parse_track_number if key=='track_number' else tag.parse_disc_number)(values)
        if number:
            return str(number)
    return ' / '.join(map(str,values))


def picture(data, columns=28):
    """Render two by four source samples per terminal cell with adaptive foreground/background."""
    if not data:
        return Text('Cover missing', style='dim')
    width = max(8, min(int(columns), 64)) * 2
    height = max(4, width // 4 * 4)
    with Image.open(BytesIO(data)) as source:
        thumb = ImageOps.pad(ImageOps.exif_transpose(source).convert('RGB'), (width, height),
                             method=Image.Resampling.LANCZOS, color=(16, 18, 27))
    pixels = thumb.load()
    dots = ((0, 0, 1), (0, 1, 2), (0, 2, 4), (1, 0, 8),
            (1, 1, 16), (1, 2, 32), (0, 3, 64), (1, 3, 128))
    def color(values):
        return '#%02x%02x%02x' % tuple(round(sum(c) / len(c)) for c in zip(*values))

    out = Text(no_wrap=True)
    for y in range(0, height, 4):
        if y:
            out.append('\n')
        for x in range(0, width, 2):
            samples = [(pixels[x+dx, y+dy], bit) for dx, dy, bit in dots]
            channels = list(zip(*(rgb for rgb, _ in samples)))
            channel = max(range(3), key=lambda i: max(channels[i]) - min(channels[i]))
            threshold = sum(channels[channel]) / len(samples)
            bright = [(rgb, bit) for rgb, bit in samples if rgb[channel] > threshold]
            dark = [rgb for rgb, _ in samples if rgb[channel] <= threshold]
            back = color(dark)
            front = color([rgb for rgb, _ in bright]) if bright else back
            out.append(chr(0x2800 + sum(bit for _, bit in bright)) if bright else ' ',
                       style=f'{front} on {back}')
    return out


def open_cover(data):
    """Open the original resolution, including front art supplied only inside a track."""
    if not data:
        raise ValueError('This album has no readable cover.')
    item = art.snapshot_artwork(data, root=Path(tag.script_folder) / '.review_artwork')
    subprocess.Popen(['xdg-open', item['path']], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def _native_value(value):
    if isinstance(value, bytes):
        return f'{len(value):,} bytes'
    if hasattr(value, 'text'):
        return _native_value(value.text)
    if hasattr(value, 'data') and isinstance(value.data, bytes):
        return f'{len(value.data):,} bytes · {getattr(value, "mime", "binary")}'
    if isinstance(value, (tuple, list)):
        return ' / '.join(_native_value(part) for part in value)
    text = str(value)
    visible = ''.join(char if char.isprintable() else ' ' for char in text[:2048])
    return visible + ('…' if len(text) > 2048 else '')


def native(path):
    handle = File(path)
    tags = getattr(handle, 'tags', None) or {}
    lines = []
    for key in sorted(tags.keys()):
        if key.casefold() in ('metadata_block_picture', 'coverart'):
            value = 'Embedded artwork'
        else:
            value = _native_value(tags[key])
        lines.append(f'{key}   {value}')
    for frame in getattr(handle, 'pictures', ()):
        lines.append(f'Picture   {frame.mime} · {len(frame.data):,} bytes')
    return '\n'.join(lines) or 'No native tags present.'


def resolved_recordings(issue):
    draft = issue.get('interpretation') or {}
    if issue.get('chosen_edition') or (ui.reviewed(issue) and draft.get('user_approved')):
        return set(draft.get('tracks') or {})
    edits = (issue.get('tag_edits') or {}).get('tracks') or {}
    return {path for path, entry in edits.items() if entry.get('title')}


def model(service, issue):
    with ui._review_render_scope():
        mapping=ui._view(service,issue)
        summary=ui._album_summary(service,issue,mapping)
        edits=ui._review_edits(service,issue,mapping)
        layout=ui._review_disc_layout(service,issue,mapping)
        remote=ui._release_disc_structure(issue,mapping)
    source={p:{k:text_value(r,k) for k,_ in (*ALBUM,*TRACK)} for p,r in mapping.items()}
    album={k:'' if summary[k] in ABSENT else str(summary[k]) for k,_ in ALBUM}
    album['album_artist'] = compilation_credit(album['album_artist'])
    album['genre']=album['genre'] or 'Unknown'
    if layout=='single':
        album['disc_total']='1'
    tracks={}
    resolved = resolved_recordings(issue)
    draft=issue.get('interpretation') or {}
    evidence={r.get('path'):r for r in (issue.get('details') or {}).get('tracks',())}
    order=lambda p:(tag.parse_disc_number(mapping[p].get('disc_number'))[0] or 1,
                    int(tag.parse_track_number(mapping[p].get('track_number'))[0] or 99999),p)
    for path in sorted(mapping,key=order):
        row=evidence.get(path) or {}
        values={k:edits['tracks'].get(path,{}).get(k) or source[path][k] for k,_ in TRACK}
        values['artist'] = compilation_credit(values['artist'])
        if remote:
            pos=remote[0].get(path)
            if pos:
                for i,k in enumerate(('disc_number','track_number')):
                    if k not in edits['tracks'].get(path,{}):
                        values[k]=str(pos[i])
        if layout=='single':
            values['disc_number']=''
        reason=row.get('review_reason') or ''
        if issue.get('chosen_edition') and path not in draft.get('tracks', {}):
            reason = 'Map this track to a slot on the chosen release.'
        choices=[]
        def candidate_order(candidate):
            record = candidate.get('details') or {}
            same_credit = tag._normalize_label(review._credit(record) or '') == tag._normalize_label(values['artist'])
            same_song = labels.same_song_label(values['title'], record.get('title') or '')
            on_album = bool(labels._named_releases(record, issue['album']))
            return (not (same_credit and same_song), not same_credit, not on_album,
                    candidate.get('status') != 'verified', candidate.get('duration_difference') is None,
                    candidate.get('duration_difference') or 0)
        for c in sorted((row.get('assessment') or {}).get('candidates',()), key=candidate_order):
            record=c.get('details') or {}
            if c.get('status') not in ('verified','probable') or not record.get('title'):
                continue
            title,artist=record['title'],review._credit(record) or values['artist']
            version=record.get('disambiguation') or ''
            if version and version.casefold() not in title.casefold():
                title += ' ('+version+')'
            if (title,artist) not in choices and (title,artist)!=(values['title'],values['artist']):
                choices.append((title,artist))
        tracks[path]=dict(values=values, reason=reason, choices=choices, resolved=path in resolved)
    group={'album':issue['album'],'tracks':list(mapping.values())}
    cover=None
    try:
        cover=(service._review_artwork_snapshot(issue['artwork_decision']) if
               (issue.get('artwork_decision') or {}).get('kind')=='review_artwork_file' else
               art.preview_cover(group,service.album_asset_root(group)))
    except (OSError, ValueError, MutagenError, Image.DecompressionBombError):
        pass
    originals={}
    for k,_ in ALBUM:
        counts=Counter(s[k] or 'Missing' for s in source.values())
        originals[k]=next(iter(counts)) if len(counts)==1 else 'Mixed · '+' / '.join(f'{v} ({n})' for v,n in counts.most_common(3))
    positions = {}
    for path, row in tracks.items():
        values = row['values']
        number = str(values['track_number']).strip()
        if number.isdecimal() and int(number):
            disc = values['disc_number'] or '1'
            positions.setdefault((disc, int(number)), []).append(path)
    collisions = [dict(disc=d, number=n, paths=paths) for (d,n),paths in positions.items() if len(paths)>1]
    compact, full = editions.options(issue)
    return dict(album=album,tracks=tracks,source=source,originals=originals, collisions=collisions, cover_data=(cover or {}).get('data'),
                cover_name=Path((cover or {}).get('source') or 'Cover missing').name,
                editions=[(editions.label(r),r['release_id']) for r in compact],
                all_editions=[(editions.label(r),r['release_id']) for r in full] if len(compact) < len(full) else [],
                chosen=issue.get('chosen_edition'), mapped=draft.get('tracks',{}),
                slots=[(f"{d}.{n}  {t['title']}",(d,n)) for (d,n),t in editions.remote_rows(draft).items()])
