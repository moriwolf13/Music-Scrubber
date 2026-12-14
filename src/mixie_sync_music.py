"""Local album identities, collision-safe destination names and copy-only artwork."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path

from mutagen import File
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from PIL import Image, ImageOps

import constants
import mixie_artwork as art
import mixie_config as config
from mixie_versions import preferred_credit
from mixie_sync_devices import digest
from mixie_sync_files import Entry, folded, relative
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


def read(entry):
    audio = File(entry.path)
    if audio is None or not getattr(audio, 'info', None):
        raise ValueError('Unrecognized audio.')
    tags = _metadata_from_audio(entry.path, audio)
    def value(key):
        return next((str(x).strip() for x in tags.get(key, ()) if str(x).strip()), '')
    def number(raw, default=0):
        return int(raw) if raw.isdecimal() and len(raw) < 7 else default
    disc, _, discs = value('disc_number').partition('/')
    track, _, count = value('track_number').partition('/')
    release = value('local_release_id') or value('catalog_number')
    if isinstance(audio.tags, ID3):
        release = str(audio.tags.get('TXXX:MusicBrainz Album Id', ''))
    frames = art.pictures(audio)
    metadata = digest([{k: v for k, v in tags.items() if k != 'path'}, release, art.picture_inventory(audio)])
    return Track(entry, preferred_credit(value('artist')), preferred_credit(value('album_artist') or value('artist')), value('album'),
                 value('title'), value('genre'), value('date')[:4], release,
                 number(disc, 1), max(number(value('disc_total') or discs, 1), number(disc, 1)),
                 number(track), number(value('track_total') or count), audio.info.length,
                 metadata, sum(len(p.data) for p in frames), bool(disc or value('disc_total')))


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


def destinations(tracks, options):
    """Reserve every plain name before allocating suffixes, including on FAT."""
    groups = defaultdict(list)
    for key, track in tracks.items():
        path = layout(track, options)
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


def convert_image(data, fmt, limit):
    try:
        return _convert_image(data, fmt, limit)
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
    return ((track.image_size and (options.artwork != 'Original' or options.resolution))
            or (options.omit_single_disc and track.discs == 1 and track.disc_tags))


def prepare_copy(path, track, options):
    """Modify only the disposable host copy. Check the encoded audio before publishing."""
    import mixie_library_merge
    audio = File(path)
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
    audio.save()
    if not mixie_library_merge.identical_encoded_audio(track.file.path, path):
        raise ValueError('Audio packets differ after applying compatibility settings.')
    out = File(path)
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
