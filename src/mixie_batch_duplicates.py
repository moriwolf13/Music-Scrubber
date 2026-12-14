"""Ephemeral, same-run duplicate audio recognition for verified automatic imports.

Identical decoded audio is the only authority for reuse; similar names,
acoustic fingerprints, albums, or release metadata cannot establish it.
No source, original receipt, archive, or library file is changed here. Each
source gets an independent staged snapshot and ordinary commit/receipt path.
"""
from __future__ import annotations

from collections import defaultdict, Counter
from media.streams import open_audio as File
import re
import subprocess
from copy import deepcopy
from pathlib import Path

import mixie_library_merge
import sort
import tag


def _album_key(album):
    """A cheap candidate filter, never an assertion of duplicate identity."""
    tracks = album.get('tracks') or []
    name = ' '.join(str(album.get('album') or '').casefold().split())
    if not name or name in {'unknown album', 'unknown', 'untitled'} or not tracks:
        return None
    editions=tuple(sorted({r for t in tracks for r in t.get('local_release_id',())}))
    catalogs=tuple(sorted({r for t in tracks for r in t.get('catalog_number',())}))
    return name, len(tracks), editions, catalogs


def _decoded_signature(path):
    """Exact native-rate decoded samples; compare channel layout and rate too.

    A double represents every supported integer PCM sample and native float
    sample exactly. Never resample or truncate samples to make copies agree.
    """
    args = ['-v', 'error', '-protocol_whitelist', 'file,pipe']
    item = File(path)
    if item is None:
        raise ValueError('Unknown audio format.')
    info = item.info
    rate, channels = info.sample_rate, info.channels
    layout = {1: 'mono', 2: 'stereo'}.get(channels)
    if not layout or rate <= 0:
        raise ValueError('Multichannel order is not established for duplicate comparison.')
    from media.streams import checked_hash
    output = checked_hash(path, ['ffmpeg', '-nostdin', *args, '-xerror', '-i', str(path), '-map', '0:a:0',
                             '-c:a', 'pcm_f64le', '-f', 'hash', '-hash', 'sha256', '-'],
                            timeout=180)
    digest = re.fullmatch(rb'SHA256=([a-fA-F0-9]{64})\s*', output.stdout)
    if not digest:
        raise ValueError('Invalid decoded audio checksum.')
    lossless = type(item).__name__ in ('FLAC', 'AIFF') or getattr(info, 'audio_format', None) in (1, 3)
    bits = getattr(info, 'bits_per_sample', 0)
    quality = (int(lossless), bits, 0 if lossless else getattr(info, 'bitrate', 0))
    return (rate, channels, layout, digest[1]), quality


class BatchDuplicates:
    """Recognize staged repeat deliveries before any AcoustID/MusicBrainz scan.

    Only buckets with the same normalized album name and track count are
    examined. Exact stream digests are expensive enough to avoid for all
    other albums but vastly cheaper than per-recording online identification.
    """
    def __init__(self, albums):
        self.representative = {}
        self.mappings = {}
        self.snapshots = {}
        self._index(albums)

    def _index(self, albums):
        groups = defaultdict(list)
        delivery_counts = Counter(key[0] for key in albums)
        for key, album in albums.items():
            if album.get('organized') or delivery_counts[key[0]] != 1:
                continue  # An album receipt may not stand in for another sibling.
            candidate = _album_key(album)
            if candidate is not None:
                groups[candidate].append((key, album))
        for group in groups.values():
            # The identical encoded streams have identical fidelity; choose the
            # better described local copy as the one full-scan representative.
            def local_quality(item):
                _key, album = item
                return sum(bool(row.get(field)) for row in album.get('tracks', ())
                           for field in ('artist', 'album_artist', 'title', 'track_number',
                                         'track_total', 'date', 'genre'))
            group.sort(key=lambda item: (-local_quality(item), str(item[0])))
            if len(group) < 2:
                continue
            signatures = defaultdict(list)
            for key, album in group:
                try:
                    pairs, hashes, fidelity = {}, {}, []
                    for row in album['tracks']:
                        path = Path(row['path']).absolute()
                        if path.is_symlink() or not path.is_file():
                            raise ValueError('Unsafe staged duplicate candidate.')
                        before = sort.file_checksum(path)
                        signature, quality = _decoded_signature(path)
                        if signature in pairs or sort.file_checksum(path) != before:
                            raise ValueError('Audio stream changed or is not unique in this album.')
                        pairs[signature] = path
                        hashes[path] = before
                        fidelity.append(quality)
                    signatures[tuple(sorted(pairs))].append((sorted(fidelity), local_quality((key, album)),
                                                             key, pairs, hashes))
                except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError):
                    continue  # An unproved equivalence goes through normal identification.
            for candidates in signatures.values():
                if len(candidates) < 2:
                    continue
                # The initial stable order breaks quality ties reproducibly.
                candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
                _, _, owner, first, first_hashes = candidates[0]
                self.snapshots[owner] = first_hashes
                for _, _, key, pairs, hashes in candidates[1:]:
                    if owner[0] == key[0]:
                        # Separate claims in a single physical import need their own receipts.
                        continue
                    self.representative[key] = owner
                    self.mappings[key] = {first[sig]: path for sig, path in pairs.items()}
                    self.snapshots[key] = hashes

    def source(self, key):
        return self.representative.get(key)

    def validated_mapping(self, key):
        if key not in self.mappings:
            return None
        reference = self.representative[key]
        for item in (key, reference):
            for path, expected in self.snapshots[item].items():
                if path.is_symlink() or not path.is_file() or sort.file_checksum(path) != expected:
                    raise RuntimeError('Previously indexed duplicate audio changed; do not reuse evidence.')
        return dict(self.mappings[key])


def ordered_deliveries(albums, duplicate_index):
    """Group preverified duplicate sources directly after their representative.

    Do not drop any delivery: every original still needs its own manifest,
    backup, working-copy verification and source-bound receipt.
    """
    dependents = defaultdict(list)
    for key in albums:
        owner = duplicate_index.source(key)
        if owner is not None:
            if owner not in albums or owner == key:
                raise ValueError('Duplicate preflight has an invalid representative.')
            dependents[owner].append(key)
    result = []
    for key in albums:
        if duplicate_index.source(key) is not None:
            continue
        result.append((key, albums[key]))
        result.extend((child, albums[child]) for child in dependents.pop(key, ()))
    if dependents or len(result) != len(albums) or {key for key, _ in result} != set(albums):
        raise ValueError('Duplicate ordering failed to preserve every original source.')
    return result


def _rebase(value, mapping):
    """Rewrite only exact, already verified source path identities in evidence."""
    if isinstance(value, Path):
        return mapping.get(value, value)
    if isinstance(value, str):
        return str(mapping[Path(value)]) if Path(value) in mapping else value
    if isinstance(value, dict):
        return {_rebase(key, mapping): _rebase(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_rebase(item, mapping) for item in value]
    if isinstance(value, tuple):
        return tuple(_rebase(item, mapping) for item in value)
    return deepcopy(value)


def reuse_verified_plan(service, original, album, mapping):
    """Rebind previously VERIFIED album evidence and re-propose NEW source tags.

    Reuse never manufactures release evidence. A first-pass plan must already
    have been independently verified and committed in the same run. The new
    files are separately backed up and reverified by test_album_plan().
    """
    if (original.get('provenance') not in ('independently_verified', 'independently_verified_partial')
            or original.get('interpretation') is not None
            or original.get('reviewed_decision') is not None
            or original.get('artwork_decision') is not None
            or original.get('manual_fields')
            or original.get('_batch_common') is None
            or not original.get('compatible_ids')
            or not original.get('identities')):
        raise ValueError('A duplicate album cannot reuse unapproved or incomplete evidence.')
    old_paths = {Path(row['path']).absolute() for row in original['audits']}
    new_paths = {Path(row['path']).absolute() for row in album['tracks']}
    if (set(mapping) != old_paths or set(mapping.values()) != new_paths
            or len(mapping) != len(new_paths)):
        raise ValueError('Duplicate proof does not cover every recording exactly once.')
    rebound = _rebase(original, mapping)
    # The independently verified release mapping is unchanged; do not silently
    # change the selected recording or album edition for a second copy.
    if set(rebound['identities']) != {str(p) for p in new_paths}:
        raise ValueError('Duplicate recording identity mapping is incomplete.')
    current = {Path(row['path']).absolute(): row for row in album['tracks']}
    for audit in rebound['audits']:
        path = Path(audit['path']).absolute()
        audit['existing'] = current[path]

    issue = service._album_issue(album)
    manifest = service.completion_source_manifest(issue)
    rebound['source_manifest'] = manifest
    rebound['source_fingerprint'] = service.completion_fingerprint(
        issue['import_name'], service._source_rows(issue, manifest), manifest)
    rebound['reviewed_decision'] = None
    rebound['artwork_decision'] = None
    rebound['manual_fields'] = {}
    rebound['tag_edits'] = service._validated_tag_edits(None, sorted(new_paths))
    rebound['album_overrides'] = {}

    matched, tracklist = rebound['matched'], rebound['release_tracks']
    common = rebound['_batch_common']
    proposal = service.tag.propose_release_numbering(
        matched, tracklist, allow_partial=rebound.get('partial', False),
        independently_verified=(not rebound.get('partial', False) and len(matched) >= 3
                                and rebound.get('provenance') == 'independently_verified'))
    proposal_common = {name: value for name, value in common.items()
                       if name not in ('album', 'album_artist', 'date')}
    proposal.extend(service.tag.propose_common_metadata(matched, proposal_common))
    proposal.extend(service.tag.propose_consistent_album_tags(matched, common, album['tracks']))
    if not common.get('album_artist') and not any(row.get('album_artist') for row in album['tracks']):
        primary = service._suggest_album_artist(album['tracks'])
        if primary:
            proposal.extend({'path': path, 'field': 'album_artist', 'value': primary,
                             'verified': False, 'source': 'unanimous_primary_track_artist'}
                            for path in matched.values())
    # Re-run the canonical field decision against the SECOND delivery's tags.
    # For example, a source carrying an independently plausible genre must not
    # inherit a first source's neutral "Unclassified" placeholder.
    album_artist = common.get('album_artist') or service._suggest_album_artist(album['tracks'])
    genre_hint = (service._catalog_genre_hint(album, album_artist)
                  if album_artist else None)
    selected_evaluation = rebound.get('_batch_evaluation')
    if not isinstance(selected_evaluation, dict):
        raise ValueError('Duplicate reuse lacks the chosen verified release evaluation.')
    fields = service._auto_album_metadata(album, common, selected_evaluation,
                                          artist_hint=album_artist, genre_hint=genre_hint)
    rebound['auto_album_fields'] = fields
    proposal.extend(service.tag.propose_required_album_metadata(
        matched, common, contextual_genre=genre_hint,
        allow_unclassified=True, canonical_genre=fields.get('genre')))
    rebound['proposals'] = proposal
    rebound.pop('_verified_changes', None)
    return rebound
