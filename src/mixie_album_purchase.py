"""Add an independently mapped purchase to its parent without rewriting owned tracks."""
from pathlib import Path
import shutil
import hashlib
import tempfile
from threading import Timer
import subprocess

from media.streams import open_audio as File
from mutagen.flac import FLAC
from mutagen.wave import WAVE

import audio

import constants
import lookup
import mixie_recording_tags as labels
import mixie_artwork
import ingest.duplicates as mixie_batch_duplicates
import mixie_library_merge as merge
import sort
import tag


def same_recording_bytes(source, existing):
    """Prefer encoded equality. Different lossless encodes must decode sample-for-sample."""
    return merge.identical_encoded_audio(source, existing) or identical_decoded_audio(source, existing)


def identical_decoded_audio(source, existing):
    """Compare decoded samples, channel layout and sample rate for a specific collision."""
    try:
        left, _ = mixie_batch_duplicates._decoded_signature(source)
        right, _ = mixie_batch_duplicates._decoded_signature(existing)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise ValueError(f'Could not verify decoded audio for {existing.name}: {error.__class__.__name__}.') from error
    return left == right


def _padding_signature(path, channels):
    """Hash every complete integer PCM frame between the first and last nonzero frames."""
    frame_size = 4 * channels
    block_size = frame_size * 32768
    zeros = bytes(block_size)
    digest = hashlib.sha256()
    total = leading = pending = 0
    started = False
    command = ['ffmpeg','-nostdin','-v','error','-xerror','-protocol_whitelist','file,pipe','-i',str(path),
               '-map','0:a:0','-c:a','pcm_s32le','-f','s32le','-']
    with tempfile.TemporaryFile() as errors, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors) as decoder:
        timer = Timer(180, decoder.kill)
        timer.start()
        try:
            while chunk := decoder.stdout.read(block_size):
                if len(chunk) % frame_size:
                    raise ValueError('Incomplete decoded PCM frame.')
                count = len(chunk)//frame_size
                total += count
                end = (len(chunk.rstrip(b'\0')) + frame_size - 1)//frame_size
                if not end:
                    if started:
                        pending += count
                    else:
                        leading += count
                    continue
                begin = 0
                if not started:
                    begin = (len(chunk)-len(chunk.lstrip(b'\0')))//frame_size
                    leading += begin
                    started = True
                while pending:
                    size = min(pending,block_size//frame_size)
                    digest.update(zeros[:size*frame_size])
                    pending -= size
                digest.update(chunk[begin*frame_size:end*frame_size])
                pending = count-end
            if decoder.wait() != 0:
                raise ValueError(f'Could not decode the complete audio in {path.name}.')
        finally:
            timer.cancel()
            if decoder.poll() is None:
                decoder.kill()
    return total, leading, pending, digest.hexdigest()


def compare_recordings(source, existing):
    """Only an occupied purchase can reuse music whose sole difference is exact digital edge silence."""
    if same_recording_bytes(source, existing):
        return {'kind':'identical'}
    result = {'kind':'different'}
    files = [File(p) for p in (source,existing)]
    if any(not (isinstance(f, FLAC) or isinstance(f,WAVE) and getattr(f.info,'audio_format',None) == 1)
           or not 1 <= getattr(f.info,'bits_per_sample',0) <= 32 for f in files):
        return result
    attributes = {(f.info.sample_rate, f.info.channels) for f in files}
    if len(attributes) != 1:
        return result
    rate, channels = attributes.pop()
    if channels not in (1,2) or rate <= 0 or abs(files[0].info.length-files[1].info.length) > audio.MAX_DURATION_DIFFERENCE:
        return result
    left, right = [_padding_signature(p,channels) for p in (source,existing)]
    # A silent file has no musical content to compare. Interior silent frames are part of the digest.
    core = left[0]-left[1]-left[2]
    changed = abs(left[1]-right[1]) + abs(left[2]-right[2])
    if (core > 0 and core == right[0]-right[1]-right[2] and left[3] == right[3]
            and 0 < changed <= audio.MAX_DURATION_DIFFERENCE*rate):
        return {'kind':'edge_silence','rate':rate,'channels':channels,'core_frames':core,'core_sha256':left[3],
                'purchase_edges':list(left[1:3]),'library_edges':list(right[1:3])}
    return result


def describe_comparison(comparison):
    if comparison['kind'] == 'identical':
        return 'Audio identical'
    if comparison['kind'] == 'owner_kept_library':
        return 'Different audio. Keep the library copy and discard the incoming copy after verification'
    if comparison['kind'] == 'different':
        return 'Audio different'
    rate = comparison['rate']
    def times(edges):
        return '/'.join(f'{n/rate:.3f}s' for n in edges)
    return ('Exact music samples match; only leading/trailing digital silence differs '
            f"(purchase {times(comparison['purchase_edges'])}, library {times(comparison['library_edges'])})")


def _audio_format(path):
    info = File(path).info
    bits = getattr(info, 'bits_per_sample', 0)
    return (f"{info.length:.3f}s, {info.sample_rate} Hz, {info.channels}ch"
            + (f", {bits}-bit" if bits else ""))


def _occupied_track_totals(slot, by_position, remote, new):
    """A repeated purchase may come from a bonus edition of an owned album."""
    same_disc = {pos: row for pos, (_, row) in by_position.items() if pos[0] == slot[0]}
    if len(same_disc) == 1:
        return tag.get_track_totals(new)
    stated = set()
    for pos, existing in same_disc.items():
        if pos == slot:
            continue
        candidate = remote.get(pos) or {}
        title = (existing.get('title') or ('',))[0]
        if (_name(existing, 'album') != _name(new, 'album')
                or not labels.same_song_label(title, candidate.get('title'))):
            return set()
        stated.update(tag.get_track_totals(existing))
    if len(stated) != 1:
        return set()
    total = next(iter(stated))
    if {pos[1] for pos in same_disc} == set(range(1, len(same_disc) + 1)) and total == len(same_disc):
        return {total}
    # A partial library disc can use a total shared by its existing files and
    # the purchaser's verified edition, provided every occupied slot fits.
    if max(pos[1] for pos in same_disc) <= total and {total} == tag.get_track_totals(new):
        return {total}
    return set()


def _slot_repair(path, row, source, new, front, art, digest, protected, total_values):
    fields = {}
    for field in ('album','album_artist','artist','title'):
        desired = new.get(field) or ()
        if len(desired) != 1 or not desired[0].strip():
            raise ValueError(f'The purchased track has no single verified {field}.')
        current = tuple(row.get(field) or ())
        value = desired[0]
        if current == (value,):
            continue
        for raw in current:
            old = raw.strip()
            same = (tag._normalize_label(old) == tag._normalize_label(value)
                    or field == 'title' and labels.same_song_label(old, value)
                    or field in ('album_artist','artist') and labels._credit_agrees(old, value, {}))
            if old and not same:
                raise ValueError(f'{path.name}: decoded audio matches, but the library {field} is '
                                 f'{old[:100]!r} and the verified purchase credits {value[:100]!r}.')
        fields[field] = value
    missing_total = not tag.get_track_totals(row) and len(total_values) == 1
    needs_core = bool(fields) or front is None
    if not needs_core and not missing_total:
        return None
    pinned = protected(path)
    if pinned and not needs_core:
        return None  # the older receipt pins this edition's own secondary numbering
    names = list(fields)
    if missing_total:
        names.append('track_total')
    if front is None:
        names.append('front cover')
    if pinned:
        raise ValueError(f'{path.name}: identical audio. The existing archive or import receipt protects the '
                         f'library file that needs these tag repairs: {", ".join(names)}.')
    prepared = source.with_name('verified-library-tags-' + source.stem + path.suffix)
    if prepared.exists() or path.stat().st_nlink != 1:
        raise ValueError('Cannot prepare an independent library metadata repair.')
    shutil.copy2(path, prepared, follow_symlinks=False)
    if sort.file_checksum(prepared).hex() != digest or prepared.is_symlink():
        raise ValueError('The existing file changed while its audio and tags were compared.')
    for field, value in fields.items():
        tag.replace_reviewed_text_on_copy(prepared, source.parent, field, value)
    if missing_total:
        tag.write_track_metadata(prepared, [{'field':'track_total','value':next(iter(total_values))}])
    tag.preserve_or_fill_cover(path, prepared, source.parent, art)
    readback = tag.read_track_metadata(prepared)
    if (any(readback[f] != (v,) for f,v in fields.items())
            or missing_total and tag.get_track_totals(readback) != total_values
            or not merge.identical_encoded_audio(path, prepared)):
        raise ValueError('Library tag repair failed readback or changed the encoded audio.')
    if front is None and not _embedded_front(prepared):
        raise ValueError('Repaired library cover failed readback.')
    return {'source':str(prepared),'before':digest,'after':sort.file_checksum(prepared).hex(),'fields':names,
            'written_tags':{**fields, **({'track_total':next(iter(total_values))} if missing_total else {})}}


def _position(metadata):
    number, _ = tag.parse_track_number(metadata['track_number'])
    disc, _ = tag.parse_disc_number(metadata['disc_number'])
    if not number or metadata['disc_number'] and not disc:
        raise ValueError('An existing library track has no usable album position.')
    return int(disc or 1), int(number)


def _name(metadata, field):
    values = metadata.get(field) or ()
    return tag._normalize_label(values[0]) if len(values) == 1 else ''


def owned_single_disc(track):
    """Use an already complete library disc and the supplied n/total as a discovery hint."""
    counts = tag.get_track_totals({field:track.get(field) or () for field in ('track_number', 'track_total')})
    if len(counts) != 1 or not _name(track,'album'):
        return {}
    total = counts.pop()
    artist = track.get('album_artist') or track.get('artist') or ()
    if not 2 <= total <= 1000 or len(artist) != 1 or len(track.get('album') or ()) != 1:
        return {}
    folder = sort._safe_directory(Path(sort.music_library_folder) / sort.safe_path_part(artist[0])
                                 / sort.safe_path_part(track['album'][0]), missing_ok=True)
    if not folder.is_dir():
        return {}
    files = [p for p in folder.rglob('*') if p.suffix.casefold() in constants.music_file_types]
    if len(files) != total:
        return {}
    owned, stated = {}, set()
    for path in files:
        sort._safe_directory(path.parent)
        if path.is_symlink() or not path.is_file():
            raise ValueError('Unsafe file in the owned album.')
        row = tag.read_track_metadata(path)
        if (not row or _name(row,'album') != _name(track,'album') or not _name(row,'title')
                or _name(row,'album_artist') != tag._normalize_label(artist[0])):
            return {}
        try:
            slot = _position(row)
        except ValueError:
            return {}
        if slot in owned:
            return {}
        owned[slot] = row['title'][0]
        stated.update(tag.get_track_totals(row))
    if set(owned) != {(1,i) for i in range(1,total+1)} or stated != {total}:
        return {}
    return owned


def matches_owned_disc(report, owned):
    tracks = report.get('tracklist') or []
    if not owned or len(tracks) != len(owned) or not getattr(tracks,'complete', True) or report.get('errors'):
        return False
    remote = {(lookup._positive_integer(r.get('disc')),lookup._positive_integer(r.get('number'))):r.get('title')
              for r in tracks}
    return remote.keys() == owned.keys() and all(labels.same_song_label(title, remote[pos]) for pos,title in owned.items())


def _embedded_front(path):
    frames = mixie_artwork.cover_frames(mixie_artwork.pictures(File(path)))
    return frames[0].data if frames else None


def reconcile(folder, snapshot, songs, assets, catalog, art, compare, *, protected, counted=False, comparisons=None, purchase_input=None, parent_totals=None, source_sequence=False):
    """Validate slots, credited tracks and covers before writing a single file."""
    by_position, by_title = {}, {}
    for name in snapshot:
        path = folder / name
        if path.suffix.casefold() not in constants.music_file_types:
            continue
        metadata = tag.read_track_metadata(path)
        if metadata is None:
            raise ValueError(f'Cannot read existing album track: {path.name}')
        slot = _position(metadata)
        if slot in by_position:
            raise ValueError(f'Multiple existing album tracks claim position {slot}.')
        by_position[slot] = path, metadata
        by_title.setdefault(_name(metadata, 'title'), []).append(slot)
    remote = {(int(r['disc']),int(r['number'])): r for r in catalog}
    repeated_partial = False
    seen = set()
    if source_sequence or counted:
        # Each owned slot must fit exactly the same stated per-disc total, even
        # when this source-only delivery describes only the newly purchased tracks.
        sizes = (parent_totals or {}).get('track_totals') or {}
        # A retest of an incomplete purchase can verify the exact same occupied
        # positions without inventing a parent total or allowing a new position.
        repeated_partial = (source_sequence and len(songs) == len(by_position)
                            and set(remote) == set(by_position)
                            and (parent_totals or {}).get('album_total') is None)
        for (disc, number), (path, row) in by_position.items():
            expected = sizes.get(str(disc), sizes.get(disc))
            if repeated_partial and expected is None and not tag.get_track_totals(row):
                continue
            if type(expected) is not int or number > expected or tag.get_track_totals(row) != {expected}:
                raise ValueError(f'The parent album count or position is uncertain at {path.name}.')
    covers = [folder/name for name in snapshot if '/' not in name and
              Path(name).stem.casefold() in ('front','cover','folder') and
              Path(name).suffix.casefold() in ('.png','.jpg','.jpeg','.webp')]
    if covers:
        # Preserve the existing primary cover's path and bytes when the new
        # delivery uses another extension. Keep booklets and original assets.
        for item in assets:
            target = Path(item['destination'])
            if target.parent == folder and target.stem.casefold() == 'cover':
                existing = next((p for p in covers if p == target), sorted(covers)[0])
                item['destination'] = str(existing)
                # The incumbent cover is also the verified source of this receipt asset.
                shutil.copyfile(existing, item['source'])
                if sort.file_checksum(item['source']).hex() != snapshot[existing.name]:
                    raise ValueError('The existing folder cover changed while preparing the merge.')
    reused, repairs = {}, {}
    for item in songs:
        source = Path(item['source'])
        new = tag.read_track_metadata(source)
        slot = _position(new)
        prior = by_position.get(slot)
        if repeated_partial:
            if slot in seen or prior is None or tag.get_track_totals(new) != tag.get_track_totals(prior[1]):
                raise ValueError('An unknown-size partial album can only reuse the same positions and totals.')
            seen.add(slot)
        if prior is None:
            if by_title.get(_name(new,'title')):
                raise ValueError('The library already has this title at a different album position.')
            for pos, (path, row) in by_position.items():
                match = remote.get(pos)
                sizes = (parent_totals or {}).get('track_totals') or {}
                stated = tag.get_track_totals(row)
                if stated and parent_totals and stated != {sizes.get(str(pos[0]), sizes.get(pos[0]))}:
                    raise ValueError(f'The purchased edition has a different track count at {path.name}.')
                if ((not match and not source_sequence) or _name(row,'album') != _name(new,'album')
                        or _name(row,'album_artist') != _name(new,'album_artist')
                        or match and lookup.normalize_title((row['title'] or ('',))[0]) !=
                           lookup.normalize_title(match.get('title') or '')):
                    raise ValueError(f'The purchased edition and existing album sequence disagree at {path.name}.')
            continue
        path, row = prior
        digest = snapshot[path.relative_to(folder).as_posix()]
        comparison = compare_recordings(source, path)
        if comparisons is not None:
            comparisons[str(path)] = comparison
        if comparison['kind'] == 'different' and purchase_input and same_purchase_slot(row,new):
            stage_path, source_sha = purchase_input
            record = keep_library_record(stage_path,source_sha,path,digest)
            if keep_library_choice(record):
                if sort.file_checksum(path).hex() != digest:
                    raise ValueError('The selected library copy changed during comparison.')
                comparison.update(kind='owner_kept_library', decision=record)
                reused[str(path)] = digest
                item['destination'] = str(path)
                continue
        if comparison['kind'] == 'different':
            raise ValueError(f'{path.name} at {slot[0]}/{slot[1]}: decoded audio differs. '
                             f'Library {_audio_format(path)}. Purchase {_audio_format(source)}. Both copies retained.')
        front = _embedded_front(path)
        totals = _occupied_track_totals(slot, by_position, remote, new)
        repair = _slot_repair(path, row, source, new, front, art, digest, protected, totals)
        if repair is None:
            reused[str(path)] = digest
        else:
            repairs[str(path)] = repair
        item['destination'] = str(path)
    return reused, repairs


def preserved(folder, before, committed, repairs):
    after = sort.file_manifest(folder)
    expected = dict(before)
    for destination, repair in repairs.items():
        relative = Path(destination).relative_to(folder).as_posix()
        if before.get(relative) != repair['before'] or committed.get(destination) != repair['after']:
            raise RuntimeError('The existing track repair differs from its verified snapshot.')
        expected[relative] = repair['after']
    if any(after.get(name) != digest for name, digest in expected.items()):
        raise RuntimeError('A pre-existing album file changed during the purchase merge.')
    allowed = set(before) | {Path(path).relative_to(folder).as_posix() for path in committed}
    if set(after) != allowed:
        raise RuntimeError('The album inventory changed during the purchase merge.')


def keep_library_record(source, source_sha, target, target_sha):
    """Identify one purchased original and one incumbent library file by path and bytes."""
    return {'version':2, 'choice':'keep_library_discard_purchase',
            'purchase':source.relative_to(Path(tag.staging_folder)).as_posix(), 'purchase_sha256':source_sha,
            'library':target.relative_to(Path(sort.music_library_folder)).as_posix(), 'library_sha256':target_sha}


def keep_library_choice(record, *, save=False):
    import json
    directory = sort._safe_directory(Path(tag.script_folder)/'.mixie_state'/'purchase-choices',
                                     create=save, missing_ok=not save)
    # A choice made when MIXIE kept originals cannot authorize discarding one.
    if record.get('version') != 2 or record.get('choice') != 'keep_library_discard_purchase':
        raise ValueError('Review this recording again under the library-only backup policy.')
    identity = {k:record[k] for k in ('purchase','purchase_sha256','library')}
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = directory/(key+'.json')
    if path.is_symlink() or path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError('Unsafe purchase-choice record.')
    if path.exists():
        saved = json.loads(path.read_bytes())
        if saved == record:
            return True
        if saved != dict(record, version=1, choice='keep_library_archive_purchase'):
            raise ValueError('The saved purchase choice or the selected library copy has changed. Review both copies.')
        if not save:
            return False
    if save:
        sort._atomic_json(path,record)
    return save


def same_purchase_slot(current, incoming):
    return (all(_name(current,k) and _name(current,k) == _name(incoming,k) for k in ('title','artist','album'))
            and _position(current) == _position(incoming))
