"""Local album identities, collision-safe destination names and copy-only artwork."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
from io import BytesIO
from pathlib import Path

from media.streams import open_audio as File
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2, TPE1, TPE2
from PIL import Image, ImageOps

import constants
import mixie_artwork as art
import mixie_config as config
from mixie_versions import compilation_changes, preferred_credit
from sync.credits import PlayerTags
from sync.devices import digest
from sync.files import Entry, folded, relative
from sort import safe_path_part
from tag import _metadata_from_audio

AUDIO = set(constants.music_file_types)
LOSSLESS = {'.flac', '.wav', '.aif', '.aiff'}


def norm(s):
    return ' '.join(folded(s).split())


def part(text):
    return safe_path_part(text or 'Unknown')


@dataclass(frozen=True)
class Track:
    file: Entry
    artist: str
    credit: str
    album: str
    title: str
    genre: str
    year: str
    release: str
    disc: int
    discs: int
    number: int
    total: int
    duration: float
    metadata: str
    image_size: int
    disc_tags: bool
    picture_format: str = ''
    picture_side: int = 0
    file_discs: int = 1
    compilation_fix: bool = False
    extra_artists: tuple = ()
    extra_credits: tuple = ()
    multiple_titles: bool = False
    player_tags: PlayerTags | None = None

    @property
    def on_player(self):
        """Render paths and compare device tags without changing the source identity."""
        if not self.player_tags:
            return self
        artist, credit, title = self.player_tags
        return replace(self, artist=artist, credit=credit, title=title,
                       extra_artists=(), extra_credits=(), player_tags=None)

    @property
    def edition(self):
        return ' / '.join((norm(self.credit), norm(self.album), norm(self.release)))

    @property
    def slot(self):
        return (norm(self.credit), norm(self.album), norm(self.artist), norm(self.title),
                self.disc, self.number)

    @property
    def source_id(self):
        return digest([self.slot, self.release, self.total, self.discs])

    def compatible(self, other):
        return (self.slot == other.slot and self.number > 0
                and abs(self.duration - other.duration) <= .05
                and (not self.release or not other.release or norm(self.release) == norm(other.release))
                and (not self.total or not other.total or self.total == other.total)
                and self.discs == other.discs and bool(self.album and self.title and self.artist))


def picture_info(pictures):
    """Only skip a requested conversion if the real headers and MIME agree."""
    formats, side = set(), 0
    for picture in pictures:
        try:
            with Image.open(BytesIO(picture.data)) as image:
                if (image.format not in ('JPEG', 'PNG') or
                        picture.mime != 'image/' + image.format.lower() or
                        len(picture.data) > art.MAX_BYTES):
                    return '', 0
                formats.add(image.format)
                side = max(side, *image.size)
        except (Image.DecompressionBombError, OSError, ValueError):
            return '', 0
    return (formats.pop() if len(formats) == 1 else ''), side


def read(entry):
    audio = File(entry.path)
    if audio is None or not getattr(audio, 'info', None):
        raise ValueError('Unrecognized audio.')
    tags = _metadata_from_audio(entry.path, audio)
    def values(key):
        return tuple(x.strip() for x in tags.get(key, ()) if x.strip())
    def value(key):
        return next(iter(values(key)), '')
    def number(raw, default=0):
        return int(raw) if raw.isdecimal() and len(raw) < 7 else default
    disc, _, discs = value('disc_number').partition('/')
    track, _, count = value('track_number').partition('/')
    release = value('local_release_id') or value('catalog_number')
    if isinstance(audio.tags, ID3):
        release = str(audio.tags.get('TXXX:MusicBrainz Album Id', ''))
    frames = art.pictures(audio)
    metadata = digest([{k: v for k, v in tags.items() if k != 'path'}, release, art.picture_inventory(audio)])
    disc_count = max(number(value('disc_total') or discs, 1), number(disc, 1))
    return Track(entry, preferred_credit(value('artist')), preferred_credit(value('album_artist') or value('artist')), value('album'),
                 value('title'), value('genre'), value('date')[:4], release,
                 number(disc, 1), disc_count,
                 number(track), number(value('track_total') or count), audio.info.length,
                 metadata, sum(len(p.data) for p in frames), bool(disc or value('disc_total')),
                 *picture_info(frames), disc_count, bool(compilation_changes(tags)),
                 values('artist')[1:], values('album_artist')[1:], len(values('title')) > 1)


def layout(track, options):
    artist = track.credit if options.filename_artist == 'Album artist' else track.artist
    album = track.album
    if options.album_format == 'Artist - Album':
        album = f'{track.credit} - {album}'
    elif options.album_format == 'Year - Album':
        album = f'{track.year or "Unknown"} - {album}'
    fields = {'Track artist': track.artist, 'Album artist': track.credit, 'Album': album,
              'Year': track.year, 'Genre': track.genre}
    folders = [part(fields[key]) for key in options.folders if key != 'None']
    if options.discs == 'Separate' or (options.discs == 'Automatic' and track.discs > 1):
        folders.append('Disc ' + str(track.disc))
    stem = config.track_stem(options.filename, artist, track.album, track.number,
                             track.title or track.file.path.stem)
    return relative(Path(*folders) / (part(stem) + track.file.path.suffix.lower()))


def _album_folders(tracks):
    """Keep the plain album title unless two editions would share a cover."""
    albums = defaultdict(dict)
    for key in sorted(tracks):
        track = tracks[key]
        albums[folded(part(track.album))].setdefault(track.edition, track)
    taken = set(albums)
    result = {}
    for editions in albums.values():
        for edition, track in sorted(editions.items()):
            name = part(track.album)
            if len(editions) > 1:
                name = part(f'{track.credit} - {track.album}')
                if folded(name) in taken:
                    name = part(f'{name} [{digest(edition)[:8]}]')
                if folded(name) in taken:
                    raise ValueError('Cannot distinguish albums: ' + name)
                taken.add(folded(name))
            result[edition] = name
    return result


def destinations(tracks, options):
    """Reserve every plain name before allocating suffixes, including on FAT."""
    groups = defaultdict(list)
    albums = {}
    if options.folders == ('Album',) and options.album_format == 'Album' and options.discs == 'Combined':
        albums = _album_folders(tracks)
    for key, track in tracks.items():
        path = layout(track, options)
        if albums:
            path = relative(Path(albums[track.edition]) / path.name)
        groups[folded(path)].append((key, path))
    taken = set(groups)
    for group in groups.values():
        if len(group) == 1:
            key, path = group[0]
            yield key, str(path)
            continue
        discs = {tracks[k].disc for k, _ in group}
        for key, path in sorted(group):
            t = tracks[key]
            label = f'Disc {t.disc}' if len(discs) > 1 else f'Track {t.number:02}'
            stem = part(f'{path.stem} ({label})')
            name = path.with_name(stem + path.suffix)
            if folded(name) in taken:
                name = path.with_name(part(f'{stem} [{digest(key)[:10]}]') + path.suffix)
            if folded(name) in taken:
                raise ValueError('Cannot distinguish output files: ' + str(name))
            taken.add(folded(name))
            yield key, str(name)


class ArtworkError(ValueError):
    """A conversion problem confined to one album, before a file is published."""


_pictures = ContextVar('converted_covers', default=None)


@contextmanager
def album_art_cache():
    """Share conversions within an album only. Never write art to the inventory."""
    token = _pictures.set({})
    try:
        yield
    finally:
        _pictures.reset(token)


def convert_image(data, fmt, limit):
    cache = _pictures.get()
    key = (hashlib.sha256(data).digest(), fmt, limit)
    if cache is not None and key in cache:
        return cache[key]
    try:
        result = _convert_image(data, fmt, limit)
        if cache is not None and len(cache) < 4 and len(result[0]) <= 4 * 1024**2:
            cache[key] = result
        return result
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        # Only BytesIO is involved here. Never swallow a filesystem failure.
        raise ArtworkError(f'Artwork conversion failed: {error}') from error


def _convert_image(data, fmt, limit):
    image, mime = art.normalized_image(data)
    with Image.open(BytesIO(image)) as im:
        target = fmt if fmt in ('JPEG', 'PNG') else im.format
        if target == im.format and (not limit or max(im.size) <= limit):
            return image, mime, im.width, im.height
        art.bounded_decode(im)
        im = ImageOps.exif_transpose(im)
        if limit:
            im.thumbnail((limit, limit), Image.Resampling.LANCZOS)
        if target == 'JPEG':
            alpha = im.convert('RGBA')
            im = Image.new('RGB', alpha.size, 'black')
            im.paste(alpha, mask=alpha.getchannel('A'))
        buf = BytesIO()
        im.save(buf, format=target, quality=94)
        if buf.tell() > art.MAX_BYTES:
            raise ValueError('Converted picture exceeds artwork limit.')
        return buf.getvalue(), 'image/' + target.lower(), im.width, im.height


def transform(track, options):
    if options.replaygain or track.compilation_fix or track.player_tags:
        return True
    if options.omit_single_disc and track.discs == 1 and track.disc_tags:
        return True
    if not track.image_size:
        return False
    resize = options.resolution and (not track.picture_side or track.picture_side > options.resolution)
    return bool(resize or options.artwork not in ('Original', track.picture_format))


def _unchanged_stream(source, copy, compare):
    # Native FLAC metadata edits leave STREAMINFO and the encoded frames
    # intact. Other containers still use the packet comparison.
    if copy.suffix.lower() == '.flac':
        from media.streams import flac_digest
        source.verify()
        with source.path.open('rb') as original, copy.open('rb') as prepared:
            before, after = flac_digest(original), flac_digest(prepared)
        source.verify()
        if before and after:
            return before == after
    return compare(source.path, copy)


def prepare_copy(path, track, options, gain=None):
    """Modify only the disposable host copy. Check the encoded audio before publishing."""
    import mixie_library_merge
    audio = File(path)
    credits = compilation_changes(_metadata_from_audio(path, audio))
    if track.player_tags:
        credits.update(track.player_tags._asdict())
    for field, value in credits.items():
        if isinstance(audio.tags, ID3):
            frame = {'artist': TPE1, 'album_artist': TPE2, 'title': TIT2}[field]
            audio.tags.setall(frame.__name__, [frame(encoding=3, text=[value])])
        else:
            audio.tags['albumartist' if field == 'album_artist' else field] = [value]
    frames = art.pictures(audio)
    if frames and (options.artwork != 'Original' or options.resolution):
        if options.artwork == 'Remove':
            if isinstance(audio, FLAC):
                audio.clear_pictures()
            else:
                audio.tags.delall('APIC')
        else:
            for picture in frames:
                picture.data, picture.mime, width, height = convert_image(
                    picture.data, options.artwork, options.resolution)
                if isinstance(audio, FLAC):
                    picture.width, picture.height = width, height
                    picture.depth = 24 if picture.mime == 'image/jpeg' else 0
                    picture.colors = 0
    if options.omit_single_disc and track.discs == 1 and track.disc_tags:
        if isinstance(audio.tags, ID3):
            audio.tags.delall('TPOS')
        elif isinstance(audio, FLAC):
            for key in ('discnumber', 'disctotal', 'totaldiscs'):
                if key in audio.tags:
                    del audio.tags[key]
    if gain:
        from sync import loudness
        loudness.write(audio, gain)
    audio.save()
    if not _unchanged_stream(track.file, path, mixie_library_merge.identical_encoded_audio):
        raise ValueError('Audio packets differ after applying compatibility settings.')
    out = File(path)
    if credits:
        saved = _metadata_from_audio(path, out)
        if any(saved[field] != (value,) for field, value in credits.items()):
            raise ValueError('Player credit or title verification failed.')
    if gain:
        loudness.verify(out, gain)
    pictures = art.pictures(out)
    if options.artwork == 'Remove' and pictures:
        raise ValueError('Artwork removal failed.')
    for photo in pictures:
        if options.artwork in ('JPEG', 'PNG') and photo.mime != 'image/' + options.artwork.lower():
            raise ValueError('Artwork verification failed.')


def front_cover(entry, options):
    if entry.path.suffix.lower() in AUDIO:
        pictures = art.cover_frames(art.pictures(File(entry.path)))
        if not pictures:
            raise ArtworkError('No embedded front cover.')
        data = pictures[0].data
    else:
        if entry.size > art.MAX_BYTES:
            raise ArtworkError('Folder cover exceeds size limit.')
        data = entry.path.read_bytes()
    return convert_image(data, 'JPEG', options.resolution)[0]
