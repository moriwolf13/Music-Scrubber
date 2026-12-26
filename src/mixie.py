import os
import sys
import audio
import mixie_terminal as terminal

# Unified terminal styles; redirected diagnostics remain unstyled.
print = terminal.themed_print
input = terminal.themed_input
import mixie_artwork
from mixie_partial_folders import live_path as live_library_path
import mixie_recording_tags as recording_tags
import mixie_cue
import lookup
import tag
import hashlib
from pathlib import Path
from io import BytesIO, StringIO
from itertools import combinations
from PIL import Image, ImageChops, ImageOps, ImageStat
import constants
import sort
import archive
from mutagen import MutagenError
from media.streams import open_audio as File
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
import json
import tempfile
import review
import zipfile
import shutil
import stat
import re
import fcntl
from copy import deepcopy
from contextlib import contextmanager, nullcontext, redirect_stdout
from threading import RLock
from contextvars import ContextVar

_session_mutex = RLock()
_session_depth = 0
_review_checkpoint = ContextVar("mixie_review_checkpoint", default=False)

def _require_installed(root):
    for release in ('deck-librarian-20261124', 'recording-tags-20261124', 'album-delivery-20261124', 'source-evidence-20261124', 'edition-evidence-20261124', 'review-resolution-20261124', 'auto-ingest-20261124', 'archive-repair-20261125', 'album-staging-20261125', 'album-folders-20261125', 'album-consolidation-20261125', 'staging-reconcile-20261125', 'staging-pairing-20261125', 'release-review-20261130', 'staged-completion-20261201', 'album-review-20261201', 'workstation-20261201', 'review-desk-20261201', 'native-workstation-20261202', 'retest-workstation-20261202', 'current-ingest-20261209', 'review-batch-20261209', 'next-flagged-track-20261209', 'reviewed-cleanup-20261209'):
        record = Path(root) / '.mixie_state' / 'installers' / release / 'install.json'
        if not os.path.lexists(record):
            continue
        if record.is_symlink() or not record.is_file():
            raise ValueError('Unsafe MIXIE installer receipt.')
        if json.loads(record.read_text(encoding='utf-8')).get('phase') not in ('installed', 'rolled_back'):
            raise RuntimeError('Code installation is incomplete. Resume the guarded installer first.')


@contextmanager
def ingest_session(*, archive_maintenance=False):
    """Serialize user-visible ingest/review/cleanup, with crash-released locking."""
    global _session_depth
    with _session_mutex:
        descriptor = None
        if _session_depth == 0:
            root = Path(tag.script_folder)
            if root.is_symlink():
                raise ValueError("Unsafe ingest lock directory.")
            if os.path.lexists(root / ".mixie-retest-in-progress.json"):
                raise RuntimeError("An interrupted library retest is pending recovery. Do not ingest.")
            descriptor = os.open(root / ".mixie-ingest.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise ValueError("Unsafe ingest lock file.")
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _require_installed(root)
                from backups.artist_folders import require_ready
                require_ready()
                import mixie_archive_layout as layout
                if not archive_maintenance and os.path.lexists(layout.state(archive.backup_folder) / layout.PENDING):
                    raise RuntimeError('Archive migration is pending. Resume it offline with mixie.py --repair-archives.')
                if not archive_maintenance and os.path.lexists(layout.state(archive.backup_folder) / 'loose-backup-relocation.json'):
                    import mixie_legacy_snapshots as snapshots
                    if snapshots.phase(archive.backup_folder) in ('shelving','restoring'):
                        raise RuntimeError('Resume loose backup relocation before ingest.')

            except BaseException:
                os.close(descriptor)
                raise
        _session_depth += 1
        try:
            yield
        finally:
            _session_depth -= 1
            if descriptor is not None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)


def _serialized(operation):
    from functools import wraps
    @wraps(operation)
    def run(*args, **kwargs):
        with ingest_session():
            return operation(*args, **kwargs)
    return run


class CleanupResults(list):
    def __init__(self, values=(), *, errors=()):
        super().__init__(values)
        self.errors = list(errors)


def _ingest_report(success=0, already=0, deferred=0, errors=0, quarantined=(), purged=(), *, awaiting_cleanup=None, provider_waiting=0, verified_library=0, inbox_problems=()):
    if awaiting_cleanup is None:
        awaiting_cleanup = len(set(quarantined) - set(purged))
    print("\n=== Ingest result ===")
    for label, value in (("Success", success), ("Library imports verified (archive pending)", verified_library), ("Already verified", already), ("Deferred", deferred + len(inbox_problems)), ("Errors", errors),
                         ("Quarantined", len(quarantined)), ("Purged", len(purged)),
                         ("Awaiting safe cleanup", awaiting_cleanup), ("Waiting for online provider", provider_waiting)):
        print(f"{label}: {max(0, value)}")
    if inbox_problems:
        print(f"Inbox deliveries deferred before scanning: {len(inbox_problems)}")
        for reason in inbox_problems:
            print('  ' + terminal._safe(reason))


def _prepare_artist_archives(*, mirror=None):
    if _import_first_enabled():
        import mixie_archive_layout as layout
        import mixie_finalizer as final
        backup = final._root()
        try:
            return layout.prepare_store(backup, mirror=mirror)
        except layout.PendingLegacyPurchase as error:
            # A previously interrupted Library ZIP may leave a valid Original
            # ahead of its album receipt. Recover from staged purchase proofs
            # before cutover, without scanning or removing either live source.
            if not _verified_imports():
                raise
            count, problems = final.finish_verified_albums(sys.modules[__name__], {}, allow_source_cleanup=False)
            if not count:
                raise ValueError(f'{error}. ' + (' '.join(problems) or 'Restore its source and receipt before retrying.')) from error
            return layout.prepare_store(backup, mirror=mirror)


def _print_archive_layout(report):
    counts = report['visible_zips']
    print(f"Artist ZIP folders: {counts['Originals']} Originals, {counts['Library']} Library.")
    if report.get('retained_zips'):
        print(f"Older album ZIPs kept for comparison: {report['retained_zips']}")
    print(f"Files outside the layout: {len(report['nonconforming_files'])}. "
          f"Unexpected directories: {len(report['unexpected_directories'])}.")


def _repair_artist_archives(mirror):
    import mixie_archive_layout as layout
    import mixie_finalizer as final
    report = _prepare_artist_archives(mirror=mirror)
    if final._state()['active'] is not None:
        raise ValueError('A source cleanup transaction is pending. Archive repair does not authorize purging it.')
    service = sys.modules[__name__]
    retained = final._recover_verified_albums(service, {}, _verified_imports())
    if retained:
        count, problems = final.finish_verified_albums(service, retained, allow_source_cleanup=False)
        print(f'Previously verified imports given a library backup: {count}.')
        for problem in problems:
            print('Source retained:', problem)
        retained_messages = (': ' + final.SHARED_UNRESOLVED, ': ' + final.SHARED_UNCLAIMED)
        hard = [p for p in problems if not p.endswith(retained_messages)]
        if hard:
            raise ValueError('Archive work remains pending: ' + hard[0])
    if retained or 'zip_inventories_read' not in report:
        report = layout.audit(archive.backup_folder, deep=True)
        layout._require_clean(Path(archive.backup_folder), report)
    return report


class ProviderUnavailable(ValueError):
    """Retryable online failure, never permission to fill gaps or approve a match."""
    def __init__(self, details):
        self.details = review._json_safe({**details, "kind": "provider_unavailable", "retryable": True})
        super().__init__(self.details["reason"])


def _identity_review_error(audits, evaluations, reason, *, provider_errors=()):
    details = review.issue_details(audits, evaluations, reason)
    errors = list(provider_errors)
    for audit in audits:
        errors.extend((audit.get("evidence") or {}).get("errors", []))
    for evaluation in evaluations:
        errors.extend(evaluation.get("errors", []))
    retryable = [error for error in errors if isinstance(error, dict) and error.get("retryable") is True]
    if retryable:
        details.update(reason="Online verification was interrupted. Retry after the provider recovers; other uncertainties may still need review.",
                       provider_errors=retryable, uncertainty_reason=details["reason"])
        return ProviderUnavailable(details)
    return review.AlbumReviewRequired(details)


def _online_album_call(operation, audits, evaluations, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except (OSError, lookup.musicbrainzngs.MusicBrainzError) as error:
        evidence = lookup.provider_error_evidence("musicbrainz", error)
        if evidence["retryable"]:
            raise _identity_review_error(audits, evaluations, "Album metadata could not be checked.",
                                         provider_errors=[evidence]) from error
        raise


# Preserve artwork disagreements for interactive review
class ArtworkReviewRequired(ValueError):
    def __init__(self, candidates, release_ids):
        self.candidates = [
            {
                "path": item.get("path", item["source"]),
                "sha256": item.get("source_sha256") or hashlib.sha256(item["data"]).hexdigest(),
                "label": item.get("label", item["source"])
            }
            for item in candidates[:3]
        ]
        self.release_ids = list(release_ids)

        super().__init__(
            "Supplied artwork does not match known covers."
        )

def album_asset_root(album, *, matched=None):
    """Return a private staged asset root, or None for shared/ambiguous extras.

    A single disc's parent is eligible only when its anchored directory number is
    corroborated by source numbering or the confirmed mapping. Unmapped audio
    beneath an ancestor must also belong to that same structurally divided album.
    Neither album['folder'] nor the presence of a cover authorizes ascent.
    """
    staging = Path(tag.staging_folder).absolute()
    paths = {Path(track["path"]).absolute() for track in album["tracks"]}
    if not paths or staging.is_symlink():
        raise ValueError("A safe staged album inventory is required for assets.")
    imports = set()
    for path in paths:
        relative = path.relative_to(staging)
        if len(relative.parts) < 2:
            raise ValueError("Album assets must remain within a staged import.")
        imports.add(relative.parts[0])
        current = staging
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError("Symlinked album asset paths are unsafe.")
        if not path.is_file() or not path.resolve().is_relative_to(staging.resolve()):
            raise ValueError("Album asset source is unavailable or unsafe.")
    if len(imports) != 1:
        raise ValueError("Album assets cannot cross staged imports.")
    import_root = staging / next(iter(imports))
    root = Path(os.path.commonpath([str(path.parent) for path in paths]))
    metadata = {Path(track["path"]).absolute(): track for track in album["tracks"]}
    mapped = {Path(path).absolute(): int(disc) for (disc, _number), path in (matched or {}).items()}

    def disc_number(path):
        match = re.fullmatch(r"(?:disc|disk|cd)[ ._-]*0*([1-9][0-9]*)", path.name, re.IGNORECASE)
        return int(match[1]) if match else None

    def private(candidate):
        # file_manifest rejects links and special files before scan_import_assets
        # can follow anything; the complete audio inventory prevents shared extras.
        inventory = {candidate / relative for relative in sort.file_manifest(candidate)
                     if Path(relative).suffix.lower() in constants.music_file_types}
        if not paths <= inventory:
            raise ValueError("Album asset inventory changed.")
        if inventory == paths:
            return True
        if (album.get('split_core') and all(p.parent == candidate for p in inventory)
                and tag._normalize_label(candidate.name) == tag._normalize_label(album['album'])):
            # Rebuild the ownership partition before trusting a cover in the
            # named album folder. A second release label is never its extra.
            siblings = [tag.read_track_metadata(p) for p in sorted(inventory)]
            if all(r and r['album'] == (album['album'],) for r in siblings):
                k = (import_root.name, album['album'])
                partition = tag._split_delivered_extras({k: {**album, 'tracks': siblings}})
                if len(partition) == 2 and {r['path'] for r in partition[k]['tracks']} == paths:
                    return True
        labels = {tag._normalize_label(value) for track in metadata.values()
                  for value in track.get("album", ()) if value.strip()}
        credits = {tag._normalize_label(value) for track in metadata.values()
                   for value in track.get("album_artist", ()) if value.strip()}
        if len(labels) != 1 or len(credits) != 1:
            return False
        for path in inventory:
            relative = path.relative_to(candidate)
            if len(relative.parts) != 2 or disc_number(candidate / relative.parts[0]) is None:
                return False
            track = metadata.get(path) or tag.read_track_metadata(path)
            if track is None:
                return False
            if ({tag._normalize_label(value) for value in track["album"] if value.strip()} != labels
                    or {tag._normalize_label(value) for value in track["album_artist"] if value.strip()} != credits):
                return False
            number = mapped.get(path, tag.parse_disc_number(track["disc_number"])[0])
            if number != disc_number(path.parent):
                return False
        return True

    if not private(root):
        return None
    disc = disc_number(root)
    if (disc is not None and root != import_root and all(
            path.parent == root and mapped.get(path, tag.parse_disc_number(metadata[path]["disc_number"])[0]) == disc
            for path in paths) and private(root.parent)):
        return root.parent
    return root


# Select verified artwork, prioritizing files supplied with the album

# Human metadata edits are bound to one immutable staged inventory. They are
# user decisions, never independent recording/release verification.
def _validated_tag_edits(edits, paths):
    import reviewing.decisions as ui
    if edits is None:
        return {"album": {}, "tracks": {}}
    if not isinstance(edits, dict) or set(edits) - {"album", "tracks"}:
        raise ValueError("Invalid saved tag edits.")
    album, tracks = edits.get("album") or {}, edits.get("tracks") or {}
    if not isinstance(album, dict) or not isinstance(tracks, dict):
        raise ValueError("Invalid saved tag edits.")
    allowed_album = dict(ui.ALBUM_FIELDS)
    allowed_track = dict(ui.TRACK_FIELDS)
    root = Path(tag.staging_folder).resolve()
    inventory = {Path(path).resolve().relative_to(root).as_posix(): Path(path).resolve() for path in paths}
    inventory.update({str(path.resolve()): path.resolve() for path in paths})
    if set(album) - set(allowed_album) or set(tracks) - set(inventory):
        raise ValueError("Saved album tags refer to an unsupported field or song.")
    result = {"album": {}, "tracks": {}}
    for field, value in album.items():
        result["album"][field] = ui.clean_value(field, value)
    for relative, fields in tracks.items():
        if not isinstance(fields, dict) or set(fields) - set(allowed_track):
            raise ValueError("Invalid individual song tag edits.")
        result["tracks"][str(inventory[relative])] = {
            field: ui.clean_value(field, value) for field, value in fields.items()
        }
    return result


def _numbering_edit_approvals(matched, tracklist, edits, existing=(), *, numbering_totals=None):
    """Number edits cannot contradict release proof or explicit offline choices."""
    result = list(existing)
    has_number_edit = any(field in values for values in edits["tracks"].values()
                          for field in ("track_number", "disc_number"))
    if not has_number_edit and not any(field in edits["album"] for field in ("track_total", "disc_total")):
        return result  # Only explicit numbering edits touch this approval path.
    if numbering_totals is not None:
        # An offline tracklist represents supplied files, not the full release.
        for (disc, number), path in matched.items():
            path = str(Path(path).resolve())
            expected = {"track_number": int(number), "disc_number": int(disc),
                        **numbering_totals[path]}
            chosen = {**edits["album"], **edits["tracks"].get(path, {})}
            for field in tag._NUMBERING_FIELDS:
                if field in chosen and int(chosen[field]) != expected[field]:
                    raise ValueError(f"Edited {field.replace('_', ' ')} disagrees with the approved offline interpretation.")
        return result
    index = {(str(Path(d.get("path")).resolve()), d.get("field")) for d in result}
    totals = _release_totals(tracklist)
    album = edits["album"]
    if "track_total" in album and int(album["track_total"]) != totals["album_total"]:
        raise ValueError("Edited album track total disagrees with the selected full release.")
    if "disc_total" in album and int(album["disc_total"]) != totals["disc_total"]:
        raise ValueError("Edited disc total disagrees with the selected full release.")
    for (disc, number), path in matched.items():
        path = Path(path).resolve()
        fields = edits["tracks"].get(str(path), {})
        expected = {"track_number": int(number), "disc_number": int(disc),
                    "track_total": totals["track_totals"][str(disc)],
                    "disc_total": totals["disc_total"]}
        for field in ("track_number", "disc_number"):
            if field in fields and int(fields[field]) != expected[field]:
                raise ValueError(f"Edited {field.replace('_', ' ')} for {path.name} conflicts with the selected release. Choose the correct edition or position.")
        metadata = tag.read_track_metadata(path)
        if metadata is None:
            raise ValueError("Cannot read original numbering for a reviewed track.")
        for field in ("track_number", "disc_number", "track_total", "disc_total"):
            was_edited = field in fields or field in album
            if not was_edited:
                continue
            if field in fields and int(fields[field]) != expected[field]:
                raise ValueError("Edited numbering does not match the selected release.")
            if tag._numbering_agrees(metadata, field, expected[field],
                                      (expected[field],)):
                continue
            key = (str(path), field)
            if key in index:
                continue
            observed = tag._numbering_existing(metadata, field)
            if observed:
                result.append({"path": str(path), "field": field,
                               "existing_value": observed, "reference_value": str(expected[field]),
                               "value": str(expected[field]), "status": "pending_application"})
                index.add(key)
    return result


def _edited_identity(identities, edits):
    for path, identity in identities.items():
        song = edits["tracks"].get(path, {})
        album = edits["album"]
        changes = {field: song.get(field, album.get(field)) if field == "artist" else song.get(field)
                   for field in ("title", "artist")}
        changes = {field: value for field, value in changes.items() if value is not None}
        if changes:
            identity.update(changes, verified=False, user_approved=True)
            tag.validate_recording_identity(identity)


def _review_artwork_snapshot(choice):
    """Read an explicit cover from our owned snapshot, never an arbitrary stale path."""
    if not isinstance(choice, dict) or choice.get("kind") != "review_artwork_file" or choice.get("status") != "pending_application":
        raise ValueError("Invalid reviewed cover choice.")
    root = Path(tag.script_folder).resolve() / ".review_artwork"
    path = Path(choice.get("path", ""))
    if (root.is_symlink() or path.is_symlink() or not path.is_file()
            or path.parent != root or path.suffix.lower() not in (".jpg", ".png")):
        raise ValueError("Saved artwork is missing or outside the managed review folder.")
    if path.stat().st_size > 20_000_000:
        raise ValueError("Saved artwork is oversized.")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 20_000_000:
            raise ValueError("Unsafe artwork snapshot.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(20_000_001)
    finally:
        os.close(descriptor)
    if (len(data) > 20_000_000 or hashlib.sha256(data).hexdigest() != choice.get("sha256")):
        raise ValueError("Saved cover bytes changed since approval.")
    with Image.open(BytesIO(data)) as image:
        mixie_artwork.bounded_decode(image)
        image.load()
        if image.format not in ("JPEG", "PNG"):
            raise ValueError("Saved cover is not a supported image.")
        mime = "image/jpeg" if image.format == "JPEG" else "image/png"
    if mime != choice.get("mime"):
        raise ValueError("Saved cover media type changed.")
    return {"mime": mime, "data": data, "source": str(path)}

def select_album_art(album, release_ids, artwork_decision=None, *, matched=None):
    if artwork_decision is not None and artwork_decision.get("kind") == "review_artwork_file":
        return _review_artwork_snapshot(artwork_decision)
    def prepare_image(data):
        normalized, mime = mixie_artwork.normalized_image(data)
        with Image.open(BytesIO(normalized)) as image:
            pixels = image.width * image.height
            mixie_artwork.bounded_decode(image)
            image.load()
            preview = ImageOps.fit(
                ImageOps.exif_transpose(image).convert("RGB"),
                (256, 256), method=Image.Resampling.LANCZOS)
            return preview, mime, pixels
    def difference(first, second):
        result = ImageChops.difference(first, second)
        return sum(ImageStat.Stat(result).mean) / 3

    # Locate supplied artwork using our existing sorter
    root = album_asset_root(album, matched=matched)
    if artwork_decision is None and album.get('tracks'):
        selected, missing = mixie_artwork.local_cover(album, root)
        if selected:
            print(f"  Folder cover from {selected['source']}. Tracks missing a cover: {len(missing)}.")
            return selected
    assets = sort.scan_import_assets(root) if root is not None else []
    local_files = sorted(
        Path(asset["path"])
        for asset in assets
        if Path(asset["path"]).suffix.lower()
        in constants.album_art_types
    )

    # Prefer a root-level cover corroborated by a front scan
    primary_covers = [
        path for path in local_files
        if path.parent == root
        and path.name.casefold() in {
            "cover.jpg", "cover.png", "cover.webp",
            "folder.jpg", "folder.png", "folder.webp"
        }
    ]
    front_scans = [
        path for path in local_files
        if path.stem.casefold() == "front"
    ]
    if len(primary_covers) == 1 and len(front_scans) == 1:
        primary = primary_covers[0]
        front = front_scans[0]
        if any(
            path.stat().st_size > 20_000_000
            for path in (primary, front)
        ):
            raise ValueError("Local cover exceeds 20 MB.")
        data, mime = mixie_artwork.normalized_image(primary.read_bytes())
        primary_preview, _, _ = prepare_image(data)
        front_preview, _, _ = prepare_image(front.read_bytes())
        score = difference(primary_preview, front_preview)
        print(f"Local front-cover image difference: {score:.2f} (0 = identical)")
        if score <= 6.0 and artwork_decision is None:
            print(f"Using corroborated local cover: {primary.name}")
            return {
                "mime": mime,
                "data": data,
                "source": str(primary)
            }

    # Trust matching local front-cover files before requesting artwork
    covers = {
        path.stem.casefold(): path
        for path in local_files
        if path.stem.casefold() in {"front", "folder", "cover"}
    }

    for first_name, second_name in (
        ("front", "folder"),
        ("front", "cover"),
        ("folder", "cover"),
    ):
        if first_name not in covers or second_name not in covers:
            continue

        first = covers[first_name]
        second = covers[second_name]

        if first.parent != second.parent:
            continue

        if any(
            path.stat().st_size > 20_000_000
            for path in (first, second)
        ):
            raise ValueError("Local cover exceeds 20 MB.")

        first_data, mime = mixie_artwork.normalized_image(first.read_bytes())
        first_preview, _, _ = prepare_image(first_data)
        second_preview, _, _ = prepare_image(second.read_bytes())

        score = difference(first_preview, second_preview)
        print(f"Local cover image difference: {score:.2f} (0 = identical)")

        if score <= 6.0 and artwork_decision is None:
            print(f"Using corroborated local cover: {first.name}")
            return {
                "mime": mime,
                "data": first_data,
                "source": str(first)
            }

    # Exclude booklet, CD, sticker and packaging scans
    comparison_files = [
        path for path in local_files
        if path.stem.casefold()
        in {"front", "folder", "cover", "front+sticker"}
    ] or local_files


    # Decode each local cover only once
    prepared_files = []

    for path in comparison_files:
        if path.stat().st_size > 20_000_000:
            raise ValueError(f"Artwork too large: {path.name}")

        raw = path.read_bytes()
        data, mime = mixie_artwork.normalized_image(raw)
        preview, _, _ = prepare_image(data)
        prepared_files.append({
            "preview": preview, "mime": mime, "data": data,
            "source": str(path), "source_sha256": hashlib.sha256(raw).hexdigest()
        })

    # Honor an explicitly approved local cover
    if artwork_decision is not None:
        if (
            artwork_decision.get("kind") != "local_artwork"
            or artwork_decision.get("status") != "pending_application"
            or sorted(artwork_decision.get("release_ids", []))
                != sorted(release_ids)
        ):
            raise ValueError("Artwork approval needs fresh review.")

        selected_path = Path(artwork_decision["path"]).resolve()

        approved = [
            item for item in prepared_files
            if (
                Path(item["source"]).resolve() == selected_path
                and item["source_sha256"] == artwork_decision["sha256"]
            )
        ]

        if len(approved) != 1:
            raise ValueError(
                "Approved artwork changed or is no longer available."
            )

        selected = approved[0]
        print("  Using explicitly approved local artwork.")

        return {
            "mime": selected["mime"],
            "data": selected["data"],
            "source": selected["source"]
        }

    # Album-art lookup is an independent step from track identity. Explicitly
    # approved offline interpretations have no release ID; search by exact
    # album AND primary album artist rather than failing with no references.
    def candidates_by_album():
        title = album.get("album")
        artist = lookup.identify_artist(album.get("tracks") or [])
        if not artist or not title:
            return []
        return lookup.find_exact_album_releases(artist, title)

    candidate_ids = list(dict.fromkeys(release_ids))[:5]
    if not candidate_ids:
        candidate_ids = candidates_by_album()

    references = {}
    provider_failures = []
    for release_id in candidate_ids:
        artwork = None
        source = f"Cover Art Archive: {release_id}"
        try:
            artwork = lookup.download_release_art(release_id, preview=True)
            if artwork is None and re.fullmatch(r"[0-9a-fA-F-]{36}", str(release_id)):
                try:
                    metadata = lookup.get_release_metadata(release_id)
                    group_id = metadata.get("release_group_id")
                    if group_id:
                        artwork = lookup.download_release_group_art(group_id, preview=True)
                        source = f"Cover Art Archive release group: {group_id}"
                except (OSError, ValueError, lookup.musicbrainzngs.MusicBrainzError):
                    pass  # Missing group coverage does not contradict an available cover.
        except (OSError, ValueError, lookup.musicbrainzngs.MusicBrainzError) as error:
            provider_failures.append(type(error).__name__)
            continue
        if artwork is None:
            continue
        try:
            reference, _, _ = prepare_image(artwork["data"])
        except (OSError, ValueError):
            continue
        references[release_id] = {"preview": reference, "source": source,
                                  "group_id": source.rsplit(": ", 1)[-1] if "release group:" in source else None}
        local_matches = []
        for candidate in prepared_files:
            score = difference(candidate["preview"], reference)
            if os.environ.get("MIXIE_VERBOSE") == "1":
                print(f"  {Path(candidate['source']).name}: difference {score:.2f}")
            if score <= 6.0:
                local_matches.append(candidate)
        if local_matches:
            hashes = {hashlib.sha256(item["data"]).digest() for item in local_matches}
            if len(hashes) > 1:
                raise ArtworkReviewRequired(local_matches, candidate_ids)
            candidate = local_matches[0]
            print("  Using corroborated local artwork.")
            return {"mime": candidate["mime"], "data": candidate["data"],
                    "source": candidate["source"]}

    # Unmatched local art is not proof that the ALBUM cover is wrong. Use
    # independently supported online front art if it resolves unambiguously;
    # otherwise retain the old explicit-review safety behavior below.
    if not references:
        if local_files:
            raise ArtworkReviewRequired(prepared_files, candidate_ids)
        raise ValueError("No reference artwork available; verified cover required before import.")
    if len(references) < len(candidate_ids):
        print("  Some edition covers are unavailable; checking all available references.")
    if provider_failures and not references:
        raise ValueError("Artwork reference lookup was interrupted; retry when online providers recover.")

    # Compare up to five exact, album-matched edition candidates. If the art
    # differs, snapshot no more than three actual front covers for review.
    cover_groups = []
    for release_id, item in references.items():
        if not any(difference(item["preview"], earlier["preview"]) <= 6.0 for earlier in cover_groups):
            cover_groups.append({**item, "release_id": release_id})
    if len(cover_groups) > 1:
        # For retail editions with distinct front covers, prefer the shared
        # release-group album cover when all release IDs have the same known
        # group. Never confuse an unrelated recording's release-group cover.
        group_ids = set()
        try:
            for identifier in candidate_ids:
                group_id = lookup.get_release_metadata(identifier).get("release_group_id")
                if not group_id:
                    break
                group_ids.add(group_id)
            else:
                if len(group_ids) == 1:
                    art = lookup.download_release_group_art(next(iter(group_ids)))
                    if art is not None:
                        data, mime = mixie_artwork.normalized_image(art["data"])
                        print("  Using common MusicBrainz album-group cover (retail editions ignored).")
                        return {"mime": mime, "data": data, "source": "Cover Art Archive album group"}
        except (OSError, ValueError, lookup.musicbrainzngs.MusicBrainzError):
            pass
        options = []
        for item in cover_groups[:3]:
            try:
                if item["group_id"]:
                    chosen = lookup.download_release_group_art(item["group_id"])
                else:
                    chosen = lookup.download_release_art(item["release_id"])
                if chosen is None:
                    continue
                data, _ = mixie_artwork.normalized_image(chosen["data"])
                snapshot = mixie_artwork.snapshot_artwork(
                    data, root=Path(tag.script_folder).resolve() / ".review_artwork")
                options.append({"path": snapshot["path"], "data": data,
                                "source": item["source"], "label": item["source"]})
            except (OSError, ValueError, lookup.musicbrainzngs.MusicBrainzError):
                continue
        if options:
            raise ArtworkReviewRequired(options, candidate_ids)
        raise ValueError("Online cover variants need review, but none could be safely cached.")

    # A common supported online cover beats a single conflicting local cover;
    # the original stays preserved unchanged in the archive.
    if local_files:
        print("  Local artwork differs from known album covers; using verified online front art.")
    # All available reference covers agree. Download once in full quality.
    for release_id, item in references.items():
        if item["group_id"]:
            selected = lookup.download_release_group_art(item["group_id"])
        else:
            selected = lookup.download_release_art(release_id)
        if selected is None:
            continue
        data, mime = mixie_artwork.normalized_image(selected["data"])
        print("  Using matching Cover Art Archive artwork.")
        return {"mime": mime, "data": data, "source": item["source"]}
    raise ValueError("Selected online artwork is unavailable; artwork remains required.")


def _album_issue(album):
    staging = Path(tag.staging_folder).resolve()
    tracks = [Path(track["path"]).absolute().relative_to(staging).as_posix()
              for track in album["tracks"]]
    names = {Path(relative).parts[0] for relative in tracks}
    if not tracks or len(set(tracks)) != len(tracks) or len(names) != 1:
        raise ValueError("Album needs a unique full staged source inventory.")
    return {"import_name": next(iter(names)), "album": album["album"], "tracks": tracks}


def _decision_list(value) -> list[dict]:
    if value is None:
        return []
    values = [value] if isinstance(value, dict) else list(value)
    decisions: list[dict] = []
    for item in values:
        if not isinstance(item, dict) or item.get("status") != "pending_application":
            raise ValueError("Saved metadata decisions need fresh approval.")
        decisions.append(item)
    return decisions


def _effective_text_decisions(decisions, paths):
    """Resolve exact-source choices before field-wide defaults, regardless of order."""
    paths = {Path(path).resolve() for path in paths}
    scoped = {}
    for decision in _decision_list(decisions):
        field = decision.get("field")
        if field in tag._NUMBERING_FIELDS:
            continue
        if field not in ("title", "artist", "album", "album_artist", "date", "genre"):
            raise ValueError("Unsupported reviewed text field.")
        path = Path(decision["path"]).resolve() if decision.get("path") is not None else None
        if path is not None and path not in paths:
            raise ValueError("Reviewed text scope is outside the mapped sources.")
        key = (path, field)
        if key in scoped:
            raise ValueError("Duplicate reviewed text scope.")
        scoped[key] = decision
    result = {}
    for path in paths:
        for field in {key[1] for key in scoped}:
            decision = scoped.get((path, field), scoped.get((None, field)))
            if decision is not None:
                result[path, field] = decision
    return result


def _issue_decisions(issue) -> list[dict]:
    decisions = list(issue.get("decisions") or [])
    for old in _decision_list(issue.get("decision")):
        if not any((item.get("path"), item.get("field")) == (old.get("path"), old.get("field")) for item in decisions):
            decisions.append(old)
    return _decision_list(decisions)


def _release_totals(tracks):
    by_disc = {}
    for track in tracks:
        by_disc.setdefault(str(track["disc"]), set()).add(str(track["number"]))
    return {"disc_total": len(by_disc), "album_total": len(tracks),
            "track_totals": {disc: len(numbers) for disc, numbers in by_disc.items()}}


def _reviewed_numbering(matched, totals):
    proposals = []
    fields = ("track_number", "track_total", "disc_number", "disc_total")
    for (disc, number), path in matched.items():
        metadata = tag.read_track_metadata(path)
        if metadata is None:
            raise ValueError("Cannot read reviewed source numbering.")
        values = {"disc_number": int(disc), "track_number": int(number), **totals[str(Path(path).resolve())]}
        snapshot = {field: tag._numbering_existing(metadata, field) for field in fields}
        for field, expected in values.items():
            if tag._numbering_agrees(metadata, field, expected, (expected,)):
                continue
            proposal = {"path": path, "field": field, "value": expected, "verified": False,
                        "user_approved": True}
            if snapshot[field]:
                proposal.update(previous=snapshot[field], numbering_snapshot=snapshot)
            proposals.append(proposal)
    return proposals


import mixie_album_defaults as album_defaults


def _primary_credit(value):
    """Normalize only explicit featured-artist suffixes, not band-name joins."""
    if not isinstance(value, str):
        return ""
    credit = re.split(r"\s+(?:feat\.?|ft\.?|featuring)\s+", value.strip(), maxsplit=1,
                      flags=re.IGNORECASE)[0]
    return tag._normalize_label(credit)


def _suggest_album_artist(tracks):
    """Conservative *hint* for the dominant lead artist, not release proof.

    A strict majority alone could mislabel compilations, split releases or
    soundtracks. Require >=80% of complete, explicit lead credits, at least
    four tracks for non-unanimous evidence, and no conflicting album-artist
    tags. Never overwrite track collaborations or an established album credit.
    """
    from collections import Counter
    if not tracks:
        return None
    explicit_album_artists = set()
    artist_rows = []
    for track in tracks:
        album_values = track.get("album_artist") or ()
        if len(album_values) > 1:
            return None
        if album_values and str(album_values[0]).strip():
            explicit_album_artists.add(tag._normalize_label(album_values[0]))
        credits = track.get("artist") or ()
        if len(credits) != 1 or not isinstance(credits[0], str) or not credits[0].strip():
            return None
        raw = re.split(r"\s+(?:feat\.?|ft\.?|featuring)\s+", credits[0].strip(),
                       maxsplit=1, flags=re.IGNORECASE)[0].strip()
        lead = _primary_credit(raw)
        if not lead or lead in {"various artists", "unknown artist"}:
            return None
        artist_rows.append((lead, raw))
    if len(explicit_album_artists) > 1:
        return None
    counts = Counter(lead for lead, _ in artist_rows)
    leader, count = counts.most_common(1)[0]
    if count != len(artist_rows) and (len(artist_rows) < 4 or count / len(artist_rows) < .80):
        return None
    if len(explicit_album_artists) == 1 and leader not in explicit_album_artists:
        return None
    return next(raw for normalized, raw in artist_rows if normalized == leader)


def _suggest_compilation_album_artist(tracks):
    """Show a Various Artists review hint; never grant write authority."""
    if len(tracks) < 3:
        return None
    lead = [_primary_credit(track["artist"][0]) for track in tracks
            if len(track.get("artist") or ()) == 1]
    if len(lead) != len(tracks) or not all(lead):
        return None
    from collections import Counter
    values = Counter(lead)
    # Three genuinely different lead artists already establish a compilation
    # fallback. This is metadata only: never evidence that a release was matched.
    return "Various Artists" if len(values) >= 3 and values.most_common(1)[0][1] < .8 * len(tracks) else None


def _catalog_genre_hint(album, album_artist):
    """Artist's modal genre: independent albums vote once, never per track."""
    from collections import Counter
    artist_key = _primary_credit(album_artist)
    if not artist_key: return None
    target = {Path(row['path']).resolve() for row in album['tracks']}
    # Genre is an optional hint, never an ingest prerequisite. One damaged
    # unrelated album must not crash a verified album's import preview.
    from mutagen import MutagenError
    catalog=[]
    for reader in (tag.group_library_albums, tag.group_staged_albums):
        try:
            groups=reader()
            catalog.extend(groups.values())
        except (OSError, ValueError, TypeError, MutagenError):
            continue
    sample={}
    for entry in catalog:
        rows=entry.get('tracks') or []
        if not rows or any(Path(row['path']).resolve() in target for row in rows): continue
        artists=set();names=set();genres=set()
        for row in rows:
            credit=row.get('album_artist') or row.get('artist') or ()
            name=row.get('album') or ()
            genre=row.get('genre') or ()
            if len(credit)!=1: artists.add(None)
            else: artists.add(_primary_credit(credit[0]))
            if len(name)==1:names.add(tag._normalize_label(name[0]))
            if len(genre)==1 and genre[0].strip() and genre[0].casefold()!='unclassified':
                genres.add(genre[0].strip())
        if artists!={artist_key} or len(genres)!=1 or len(names)!=1: continue
        name=next(iter(names));genre=next(iter(genres))
        if name in sample and sample[name]!=genre:sample[name]=None
        else:sample[name]=genre
    valid=[genre for genre in sample.values() if genre]
    if not valid:return None
    votes=Counter(genre.casefold() for genre in valid)
    winner,count=votes.most_common(1)[0]
    if count*4<len(valid)*3 or list(votes.values()).count(count)>1:return None
    choice=next(genre for genre in valid if genre.casefold()==winner)
    try:tag.validate_manual_metadata({'genre':choice})
    except (ValueError,TypeError):return None
    return choice


def _auto_album_metadata(album, common, evaluation, *, artist_hint=None, genre_hint=None):
    """Canonical tag proposals AFTER independently established recording mapping."""
    from collections import Counter
    fields={}
    title=common.get('album')
    if isinstance(title,str) and title.strip():
        fields['album']=title.strip()
        labels=[v.strip() for row in album['tracks'] for v in row.get('album',()) if v.strip()]
        # A single incorrectly tagged song must not downgrade an otherwise
        # corroborated deluxe album to the plain retail display title.
        if labels and len(evaluation.get('tracklist',[]))==len(album['tracks']):
            variants=Counter(tag._normalize_label(value) for value in labels)
            preferred,count=variants.most_common(1)[0]
            if count*4>=len(labels)*3:
                original=next(v for v in labels if tag._normalize_label(v)==preferred)
                suffix=re.fullmatch(r'(.+?)\s*\(\s*(Deluxe|Expanded)(?: Edition)?\s*\)',original,re.I)
                if suffix and tag._normalize_label(suffix[1])==tag._normalize_label(title):
                    # Refuse if the dissenters claim an unrelated album.
                    if all(tag._normalize_label(v) in (preferred,tag._normalize_label(title)) for v in labels):
                        fields['album']=f'{suffix[1].strip()} ({suffix[2].title()})'
    artist=common.get('album_artist') or artist_hint or album_defaults.album_artist(album['tracks'])
    if isinstance(artist,str) and artist.strip():fields['album_artist']=artist.strip()
    known = common.get('date') or album_defaults.prevalent(album['tracks'], 'date')
    if known:
        fields['date'] = tag.validate_manual_metadata({'date': known})['date']
    genre = album_defaults.prevalent(album['tracks'], 'genre') or genre_hint
    if genre and not tag.is_uncertain_genre(genre):
        fields['genre'] = genre
    return fields


def _edition_title_key(title):
    """Treat explicitly unmodified/original mix labels as nonmaterial typography.

    Never collapse remixers, live/acoustic versions, radio edits, remasters,
    featuring credits beyond the existing normalization policy, or take a
    best-scoring candidate in place of missing evidence.
    """
    value = lookup.normalize_title(title)
    value = re.sub(r"(?:\s+-\s+|\s*\()(?:(?:original|album) (?:mix|version))\)?$", "", value).strip()
    # Equivalent square-bracket label punctuation, NOT equivalent audio versions.
    value = re.sub(r"\[([^\[\]]+)\]", r" - \1", value)
    # Editorial remaster labels alone cannot establish a different recording.
    # Live, remix, acoustic, edit and alternate takes remain material.
    value = re.sub(r"\s*(?:\(|\s+-\s*)(?:(?:\d{4}\s+)?(?:digital\s+)?remaster(?:ed)?)\)?$", "", value, flags=re.I)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _corroborated_release_type(album, common, release_ids, audits):
    expected = common.get("album")
    if not isinstance(expected, str):
        return None
    normalize = tag._normalize_label
    strip_single = lambda value: value.removesuffix(" - single")
    expected = normalize(expected)
    needs_type = any(normalize(value) != expected and strip_single(normalize(value)) == strip_single(expected)
                     for track in album["tracks"] for value in track.get("album", ()))
    if not needs_type:
        return None
    types = {identifier: set() for identifier in release_ids}
    for audit in audits:
        for release in (audit.get("details") or {}).get("release-list", []):
            if release.get("id") in types:
                group = release.get("release-group", {})
                kind = release.get("type") or group.get("primary-type") or group.get("type")
                if isinstance(kind, str):
                    types[release["id"]].add(kind.strip().casefold())
    for identifier, values in types.items():
        if values:
            continue
        try:
            metadata = lookup.get_release_metadata(identifier)
            # Metadata and corroborated primary type arrive together; do not
            # issue a redundant request or infer the type when it is absent.
            kind = metadata.get("release_type") or metadata.get("type")
            if isinstance(kind, str):
                values.add(kind.strip().casefold())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, lookup.musicbrainzngs.MusicBrainzError) as error:
            # A type lookup outage cannot turn a storefront label into evidence.
            print(f"Release type remains uncorroborated for {identifier}: {error}")
    return "Single" if types and all(values == {"single"} for values in types.values()) else None


def _musical_release_signature(evaluation):
    """Canonical ordered (source, recording) sequence; ignore physical media."""
    tracks = {(int(row["disc"]), int(row["number"])): row
              for row in evaluation["tracklist"]}
    return tuple((str(Path(evaluation["matched"][position]).resolve()),
                  tracks[position]["recording_id"])
                 for position in sorted(evaluation["matched"]))


def _source_names_explicit_edition(title):
    """Protect intentional retail/bonus/pressing selections from US fallback."""
    text = str(title or "")
    return bool(re.search(r"\([A-Za-z]{2,10}[- ]\d{2,8}\)\s*$", text)
                or re.search(
                    r"\b(?:deluxe|expanded|extended|anniversary|bonus|special edition|remix|live|acoustic)\b",
                    text, flags=re.I))


def _preferred_music_release(compatible, tracks, *, standard_us_digital=False):
    """Choose a representation of the same independently verified music.

    Standard US digital is only an edition *tie-breaker* after complete audio
    mapping and musical-sequence agreement. Country or track numbers never
    serve as evidence that two different audio recordings are equivalent.
    """
    source_discs = set()
    for track in tracks:
        value = (track.get("disc_number") or ())
        number = tag.parse_disc_number(value)[0] if value else None
        if isinstance(number, int) and number > 0:
            source_discs.add(number)
    wanted = len(source_discs) if len(source_discs) > 1 else 1
    import mixie_config
    region = mixie_config.load()['release_region'] if standard_us_digital else None
    def score(item):
        media = len({int(row["disc"]) for row in item[1]["tracklist"]})
        if not standard_us_digital:
            return (media != wanted, media, str(item[0]))
        formats = {str(row.get("medium_format") or "").strip().casefold()
                   for row in item[1]["tracklist"]}
        digital = formats == {"digital media"}
        try:
            metadata = lookup.get_release_metadata(item[0])
        except AssertionError:
            raise  # Preserve the isolated test runner's provider safety guard.
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                lookup.musicbrainzngs.MusicBrainzError):
            metadata = {}
        status = str(metadata.get("status") or "").strip().casefold()
        # Explicitly unofficial/bootleg releases are never preferred over
        # official or unknown-status equivalents.
        unofficial = bool(status) and status != "official"
        # Exact sequence length is filtered by caller; no deluxe/bonus content
        # can become complete merely by ranking it above a standard edition.
        territory = mixie_config.region_rank(metadata, region)
        return (unofficial, territory, not digital, media != wanted, media, str(item[0]))
    return min(compatible, key=score)



def _overlapping_artist_credit(source, identified):
    """Use one shared lead artist when a joint credit overlaps a solo credit.

    Only explicit, whole artist names count. A substring like "Halo" must
    never match "Halestorm", and unrelated artists never get collapsed.
    """
    if not isinstance(source, str) or not isinstance(identified, str):
        return None
    def parts(value):
        return [part.strip() for part in re.split(r"\s+(?:&|and)\s+", value, flags=re.I)
                if part.strip()]
    local, remote = parts(source), parts(identified)
    if len(local) == len(remote) == 1:
        return None
    matched = {tag._normalize_label(part) for part in local} & {
        tag._normalize_label(part) for part in remote}
    if len(matched) != 1:
        return None
    value = next(iter(matched))
    return next(part for part in remote if tag._normalize_label(part) == value)


def _feature_aware_identity(details, release_title, title, existing):
    """Use documented guest credit in title; retain the lead artist for sorting.

    An unsupported source-only feature assertion is not identity proof; two
    different known guest names cannot silently be treated as the same take.
    Genuine joint artists ("and", "&") are never demoted by this rule.
    """
    remote_artist = details.get("artist-credit-phrase") or details.get("artist") or ""
    if not isinstance(remote_artist, str) or not remote_artist.strip():
        raise ValueError("Audio recording lacks supported performer credit.")
    feat = re.compile(r"(?:\(|\[)?\s*(?:feat\.?|ft\.?|featuring)\s+([^\])]+)", re.I)
    guest_match = feat.search(remote_artist)
    lead = remote_artist[:guest_match.start()].strip() if guest_match else remote_artist.strip()
    lead = lead.rstrip(" ([,-")
    if not lead:
        raise ValueError("Invalid lead artist credit.")
    source_title = (existing.get("title") or ("",))[0] if existing else ""
    source_artist = (existing.get("artist") or ("",))[0] if existing else ""
    # User preference: Halestorm vs Halestorm & I Prevail becomes Halestorm,
    # not a manual-review conflict. The recording's source remains unmodified.
    lead = _overlapping_artist_credit(source_artist, lead) or lead
    claimed = feat.search(source_title) or feat.search(source_artist)
    release_guest = feat.search(release_title or "")
    remote_guest = guest_match or release_guest
    # The source can name a different guest than the standard release. If the
    # source/release song titles agree after dropping feature-credit suffixes,
    # prefer the selected release's actual credits on the independent copy.
    # Do not turn a genuinely different song/live/remix title into a match.
    same_song = (isinstance(source_title, str) and bool(source_title.strip())
                 and isinstance(release_title, str) and bool(release_title.strip())
                 and lookup.normalize_title(source_title) == lookup.normalize_title(release_title))
    if claimed and remote_guest and tag._normalize_label(claimed[1]) != tag._normalize_label(remote_guest[1]):
        # "Rory Rodriguez of Dayseeker" and "Dayseeker" refer to the same
        # documented guest. Other disputed guests use release credit only when
        # the exact song name is corroborated by the matched release.
        expected_band = tag._normalize_label(claimed[1])
        verified_guest = tag._normalize_label(remote_guest[1])
        if not ((expected_band and verified_guest.endswith(" of " + expected_band)) or same_song):
            raise ValueError("Different featured performers are credited for different songs; review required.")
    if claimed and remote_guest is None and not same_song:
        raise ValueError("Source names a guest performer but the selected recording cannot corroborate it.")
    result_title = title
    if remote_guest and not feat.search(result_title or ""):
        if release_guest and isinstance(release_title, str):
            result_title = release_title
        elif (source_title and feat.search(source_title)
              and lookup.normalize_title(source_title) == lookup.normalize_title(result_title)
              and tag._normalize_label(feat.search(source_title)[1])
              == tag._normalize_label(remote_guest[1])):
            # Source may supply the same verified feature, but an unsupported
            # different guest must NEVER survive as the output title.
            result_title = source_title
        else:
            result_title = f"{result_title} (feat. {remote_guest[1].strip()})"
    return result_title, lead


def _confirmed_complete_single_disc(source_tracks, expected):
    """Corroborated source completeness for candidate *count* screening only.

    This never authenticates song names, sequence, release identity or audio.
    Duplicated/unknown numbers, conflicting totals and multidisc collections
    leave all candidates eligible.
    """
    if expected < 3 or len(source_tracks) != expected:
        return False
    numbers = set()
    for row in source_tracks:
        if not isinstance(row, dict):
            return False
        if tag.get_track_totals(row) != {expected}:
            return False
        number, embedded = tag.parse_track_number(row.get("track_number") or ())
        if number is None or (embedded is not None and embedded != expected):
            return False
        disc = row.get("disc_number") or ()
        if disc and (len(disc) != 1 or str(disc[0]).split("/")[0].strip() != "1"):
            return False
        if number in numbers:
            return False
        numbers.add(number)
    return numbers == {f"{number:02d}" for number in range(1, expected + 1)}


def _album_discovery_names(album_name):
    """Search source identity and its display-only Single suffix, never guess an edition.

    A filename like ``Tapeworms - Single`` is an organization label, but the
    MusicBrainz release itself may be named just ``Tapeworms``. Both queries
    nominate candidates ONLY. They never authorize an audio mapping.
    """
    if not isinstance(album_name, str):
        return ()
    name = album_name.strip()
    if not name or lookup.normalize_title(name) in ("unknown", "unknown album", "untitled"):
        return ()
    alternatives = [name]
    bare = re.sub(r"\s*(?:\(single\)|[-–—]\s*single)\s*$", "", name, flags=re.I).strip()
    if bare and bare != name:
        alternatives.append(bare)
    from ingest.source_sequence import album_base
    base = album_base(name)
    if base and base != name:
        alternatives.append(base)
    # Retail bundles often describe both masterings and the year alongside the album name.
    if re.search(r'\boriginal\s+(?:and|&|\+)\s+remaster(?:ed)?\b', name, re.I):
        base = re.split(r'\s+[-–—]\s+|\s*\(\s*(?:19|20)\d{2}\s*\)',name,maxsplit=1)[0].strip()
        if base:
            alternatives.append(base)
    return tuple(dict.fromkeys(alternatives))


def _nominate_named_album_releases(album_name, album_artist, audits):
    """Bounded artist + exact-title discovery; a search hit is NEVER proof.

    Require genuine assessment records before online fallback. Legacy/prepared
    testing results without the full audit are not independently sufficient.
    Fail visibly on unexpected test network access; ordinary provider failure
    does not pretend that an album does not exist.
    """
    names = _album_discovery_names(album_name)
    if (not names or not isinstance(album_artist, str) or not album_artist.strip()
            or not audits or not all(isinstance(row.get("assessment"), dict) for row in audits)):
        return []
    existing = (audits[0].get('existing') or {}) if len(audits) == 1 else {}
    song = (existing.get('title') or ('',))[0]
    source_album = (existing.get('album') or ('',))[0]
    query_single = (recording_tags.unspecified_parent(song, source_album)
                    and lookup.edition_name(album_name) == lookup.edition_name(recording_tags._base_title(song)))
    found = []
    for name in names[:2]:
        try:
            discovered = (lookup.find_exact_album_releases(album_artist, name, official_single=True)
                          if query_single else lookup.find_exact_album_releases(album_artist, name))
        except AssertionError:
            raise
        except (OSError, ValueError, TypeError, KeyError, lookup.musicbrainzngs.MusicBrainzError):
            if query_single and not found and tag._normalize_label(source_album) in ('', 'unknown', 'unknown album'):
                raise  # An interrupted single search cannot establish an empty catalog result.
            continue
        for candidate in discovered:
            if isinstance(candidate, str) and candidate and candidate not in found:
                found.append(candidate)
    return found[:10]


def _independent_named_single_partial(album, audits, report, source_manifest):
    """A one-file partial parent release, with BOTH independent audio and catalog proof.

    Source tags cannot identify a recording. The verified acoustic ID must map
    uniquely to one position in the exact named public release, whose lead
    credit and song title also agree. An explicit Single label must identify a
    real Single release. Competing mapped positions are vetted later.
    """
    if (len(audits) != 1 or len(album.get('tracks') or ()) != 1
            or not isinstance(source_manifest, dict) or not source_manifest.get('provenance')
            or report.get('errors') or len(report.get('matched') or {}) != 1):
        return False
    audit = audits[0]
    accepted = lookup._accepted_recording(audit, independent=True)
    assessment = audit.get('assessment') or {}
    if (accepted is None or assessment.get('errors') or assessment.get('complete') is not True):
        return False
    title = (album.get('tracks') or [{}])[0].get('title') or ()
    title = title[0] if isinstance(title, (tuple, list)) and len(title) == 1 else None
    source_artist = _suggest_album_artist(album['tracks'])
    if not source_artist or not isinstance(title, str) or not title.strip():
        return False
    remote = { (int(row['disc']), int(row['number'])):row
               for row in report.get('tracklist') or [] if isinstance(row, dict)
               and str(row.get('disc','')).isdigit() and str(row.get('number','')).isdigit() }
    position = next(iter(report['matched']))
    item = remote.get(position)
    if (not item or item.get('recording_id') != accepted['id']
            or lookup.normalize_title(item.get('title') or '') != lookup.normalize_title(title)):
        return False
    # This extra catalog request only filters audio-mapped candidates; it does
    # not select an album by text or suppress a conflicting audio version.
    metadata = lookup.get_release_metadata(report['release_id'])
    target_names = _album_discovery_names(album.get('album'))
    if (not target_names or not isinstance(metadata, dict)
            or not isinstance(metadata.get('album'), str)
            or not any(lookup.normalize_title(value) == lookup.normalize_title(metadata['album'])
                       for value in target_names)
            or tag._normalize_label(metadata.get('album_artist') or '') != tag._normalize_label(source_artist)):
        return False
    source_label = album.get('album') or ''
    if (re.search(r'(?:\(single\)|[-–—]\s*single)\s*$', source_label, flags=re.I)
            and str(metadata.get('release_type') or '').casefold() != 'single'):
        return False
    # Avoid promoting a catalog edition when independent audio has a viable
    # different live/remix/re-recorded identity, despite this partial match.
    candidates = assessment.get('candidates') or ()
    if lookup.unresolved_recording_version(accepted, candidates):
        return False
    return True


@lookup.musicbrainz_album()
def preview_album(
    album, api_key, reviewed_decision=None, artwork_decision=None,
    manual_fields=None, interpretation=None, tag_edits=None, *, auto_mode=False
):
    """Choose a release and prepare a complete album plan without publishing music."""
    from ingest.plan import plan_album
    return plan_album(sys.modules[__name__], album, api_key, reviewed_decision, artwork_decision,
        manual_fields, interpretation, tag_edits, auto_mode=auto_mode)


# Compare existing embedded artwork with a verified cover
def artwork_difference(first_data, first_mime, second_data, second_mime):
    def preview(data, expected_mime):
        if not data or len(data) > 20_000_000:
            raise ValueError("Artwork is missing or too large.")

        with Image.open(BytesIO(data)) as image:
            mixie_artwork.bounded_decode(image)
            image.load()

            if (
                image.format not in ("JPEG", "PNG")
                or Image.MIME.get(image.format) != expected_mime
            ):
                raise ValueError("Artwork format or MIME mismatch.")

            return ImageOps.fit(
                ImageOps.exif_transpose(image).convert("RGB"),
                (256, 256),
                method=Image.Resampling.LANCZOS
            )

    first = preview(first_data, first_mime)
    second = preview(second_data, second_mime)

    difference = ImageChops.difference(first, second)

    return sum(ImageStat.Stat(difference).mean) / 3

# Test an album's corrections on temporary copies only
@_serialized
def _receipt_protected_destinations(recent_receipts=()):
    """Never retag bytes already bound by a completed or same-batch receipt."""
    result = {}
    def add(receipt):
        if not isinstance(receipt, dict):
            raise ValueError("Malformed completed import receipt.")
        for path, expected in receipt.items():
            if not isinstance(path, str) or not isinstance(expected, str):
                raise ValueError("Invalid protected completion entry.")
            result.setdefault(str(live_library_path(Path(path).absolute())), set()).add(expected)
    for identity, entry in load_completed_reviews().items():
        # Retained history records are immutable audit evidence, not active
        # completion authority. A file may legitimately have multiple historical
        # hashes after receipt replacement. Enforcing every obsolete digest as
        # the current live digest would incorrectly reject another delivery of
        # the same encoded album. The active receipt remains protected below.
        if isinstance(identity, str) and identity.startswith('history:'):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get('receipt'), dict):
            raise ValueError("Malformed existing completed import record.")
        add(entry['receipt'])
    if _import_first_enabled():
        for entry in _verified_imports().values():
            if not isinstance(entry, dict) or not isinstance(entry.get('receipt'), dict):
                raise ValueError('Malformed import-only receipt record.')
            # Even a now-stale import-only claim protects its library path from
            # silent replacement. The merge layer can reuse unchanged encoded
            # audio, but may not overwrite a file with changed history.
            add(entry['receipt'])
        # A retired claim is no longer valid for skipping scans or deletion,
        # but its historical library destination still needs overwrite safety.
        # Do not discard that protection merely to quiet active review work.
        for entry in _retired_import_receipts().values():
            if not isinstance(entry, dict) or not isinstance(entry.get('receipt'), dict):
                raise ValueError('Malformed retired import receipt record.')
            add(entry['receipt'])
    for receipt in recent_receipts:
        add(receipt)
    return result


def _import_first_enabled():
    """Every installation uses verified library-first finalization."""
    path = _state_path('.mixie-import-first.json')
    if not path.exists():
        return True
    with path.open('r', encoding='utf-8') as stream:
        state = json.load(stream)
    if state != {'version': 1, 'mode': 'verified_library_first'}:
        raise ValueError('Invalid MIXIE import-first configuration.')
    return True


def _verified_imports():
    """Load import-only receipts; never turn them into cleanup authorization."""
    path = _state_path('.verified_imports.json')
    if not path.exists():
        return {}
    with path.open('r', encoding='utf-8') as stream:
        state = json.load(stream)
    if not isinstance(state, dict) or state.get('version') != 1 or not isinstance(state.get('entries'), dict):
        raise ValueError('Invalid import-only receipt ledger.')
    return state['entries']




def _retired_import_receipts():
    path = _state_path('.retired_import_receipts.json')
    if not path.exists():
        return {}
    with path.open('r', encoding='utf-8') as stream:
        state = json.load(stream)
    if (not isinstance(state, dict) or state.get('version') != 1
            or not isinstance(state.get('entries'), dict)):
        raise ValueError('Invalid retired import receipt history.')
    return state['entries']


def _refresh_staged_import_receipts(albums):
    """Reconcile import-only *claims* against albums actually staged now.

    A prior receipt is neither an active review request nor permanent permission
    to skip a new scan. Rebase a receipt only after independently checking EVERY
    current source track and EVERY current library output against its original
    pinned hashes. Otherwise retire the now-inapplicable claim to immutable
    history before removing it from the active ledger. Neither outcome grants
    source cleanup, and finalized archive/cleanup journals are never edited.
    """
    if not _import_first_enabled():
        return (0, 0)
    records = _verified_imports()
    if not records:
        return (0, 0)
    staged = {}
    for album in albums.values():
        issue = _album_issue(album)
        key = (issue['import_name'], tuple(sorted(issue['tracks'])))
        if key in staged:
            raise RuntimeError('Duplicate staged album identity; cannot refresh receipts.')
        staged[key] = issue
    refreshed, retired = {}, {}
    for old_key, entry in list(records.items()):
        if (not isinstance(entry, dict) or not isinstance(entry.get('source_manifest'), dict)
                or not isinstance(entry.get('tracks'), list)
                or not isinstance(entry.get('input_map'), dict)
                or not isinstance(entry.get('asset_outputs'), dict)
                or not isinstance(entry.get('receipt'), dict)):
            raise ValueError('Malformed verified import receipt; refuse refresh.')
        issue = staged.get((entry['source_manifest'].get('import_name'),
                            tuple(sorted(entry['tracks']))))
        if issue is None:
            continue  # Receipts for unrelated deliveries are untouched.
        stage_root = Path(tag.staging_folder)
        current_stage = stage_root / issue['import_name']
        if stage_root.is_symlink() or current_stage.is_symlink():
            raise RuntimeError('Unsafe staged source; import receipt refresh refused.')
        if not current_stage.is_dir():
            continue  # Receipts for physically retired deliveries are untouched.
        if is_library_import_verified(issue, {old_key: entry}):
            continue
        candidate = None
        try:
            current = completion_source_manifest(issue)
            # Source ownership, all audio hashes, output hashes and asset hashes
            # must validate as a complete set, not just a common album name.
            old_proof = entry['source_manifest'].get('provenance') or {}
            if old_proof.get('kind') == 'organized_album' and old_proof != current.get('provenance'):
                raise ValueError('The grouped album belongs to a different set of original deliveries.')
            trial = deepcopy(entry)
            trial['source_manifest'] = current
            _validate_library_only_entry(trial, issue, current)
            key = completion_fingerprint(issue['import_name'], _source_rows(issue, current), current)
            if key not in records and key not in refreshed:
                candidate = (key, trial)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            pass
        retired[old_key] = deepcopy(entry)
        if candidate is not None:
            refreshed[candidate[0]] = candidate[1]
    if not retired:
        return (0, 0)
    history_path = _state_path('.retired_import_receipts.json')
    history = {'version': 1, 'entries': _retired_import_receipts()}
    from reviewing.session import fresh
    if fresh.get():
        history['entries'] = {k:{'receipt':v['receipt']} for k,v in history['entries'].items()}
    for key, row in retired.items():
        if fresh.get():
            row={'receipt':row['receipt']}
        if key in history['entries'] and history['entries'][key] != row:
            raise RuntimeError('Historical receipt collision; refuse refresh.')
        history['entries'][key] = row
    # Failure here leaves current receipts active; the historical proof is
    # durable BEFORE a claim can be deactivated or replaced.
    _write_state(history_path, history)
    for key in retired:
        del records[key]
    records.update(refreshed)
    _write_state(_state_path('.verified_imports.json'),
                 {'version': 1, 'entries': records})
    if refreshed:
        print(f'  Reverified {len(refreshed)} import receipt(s) against current staged albums and library files.')
    dropped = len(retired) - len(refreshed)
    if dropped:
        print(f'  Retired {dropped} obsolete import receipt(s) to history; affected staged albums will be rescanned.')
    return (len(refreshed), dropped)

def _validate_library_only_entry(entry, issue, manifest):
    """Validate exact source/payload identity and every current output checksum.

    No original/archive/cleanup proof is implied by a successful result.
    """
    _validate_input_map(entry, issue, manifest)
    receipt = entry['receipt']
    raw_library = Path(sort.music_library_folder)
    if raw_library.is_symlink():
        raise RuntimeError('Music Library root is a symbolic link.')
    library = raw_library.resolve()
    if not library.is_dir():
        raise RuntimeError('Music Library root is not safe.')
    for destination, expected in receipt.items():
        if not isinstance(destination, str) or not isinstance(expected, str):
            raise RuntimeError('Invalid import-only file checksum.')
        from ingest.ownership import historical
        logical = live_library_path(destination)
        if not logical.is_relative_to(library) or '..' in logical.parts:
            raise RuntimeError('Library receipt crosses its root.')
        path = historical(logical)
        if not os.path.lexists(path) and len(logical.relative_to(library).parts) >= 3:
            from backups.singles import verified_members
            album = library.joinpath(*logical.relative_to(library).parts[:2])
            if verified_members(album).get(logical.relative_to(album).as_posix()) == expected:
                continue
        # Reject links at any destination component, even if a parent symlink
        # happens to resolve back inside the Music Library tree.
        current_parent = path.parent
        unsafe_parent = False
        while current_parent != library and current_parent != current_parent.parent:
            if current_parent.is_symlink():
                unsafe_parent = True
                break
            current_parent = current_parent.parent
        if (unsafe_parent or path.is_symlink() or not path.is_file()
                or path.resolve() != path
                or sort.file_checksum(path).hex() != expected):
            raise RuntimeError(f'Verified library destination changed: {destination}')
    return True


def is_staged_album_already_imported(issue, entries=None):
    """Read-only album-level skip, independent of unrelated shared-folder files.

    A new sibling can change the full source manifest even when an album's
    own audio and imported library bytes have not changed. This proof ONLY
    avoids unnecessary provider calls; it never authorizes archive cleanup.
    Destructive finalization continues to require complete provenance.
    """
    try:
        name, tracks = issue['import_name'], sorted(issue['tracks'])
        if not sort._safe_name(name) or not tracks:
            return False
        stage = sort._safe_directory(Path(sort.staging_folder) / name)
        rows = []
        # Include old import receipts and durable finalized receipts, which may
        # outlive the separate import-only ledger on migrated installations.
        evidence = list((entries if entries is not None else _verified_imports()).values())
        import mixie_finalizer
        evidence.extend(row.get('import_receipt') for row in
                        mixie_finalizer._state()['finalized'].values())
        candidates = [entry for entry in evidence if isinstance(entry, dict)
                      and entry.get('tracks') == tracks
                      and (entry.get('source_manifest') or {}).get('import_name') == name]
        for entry in candidates:
            manifest = entry['source_manifest']
            try:
                if ((manifest.get('provenance') or {}).get('kind') == 'organized_album'
                        and completion_source_manifest(issue) != manifest):
                    continue
                source_rows = _source_rows(issue, manifest)
                if set(entry.get('input_map') or {}) != set(tracks):
                    continue
                for relative, expected in source_rows:
                    path = stage / Path(relative).relative_to(name)
                    sort._safe_directory(path.parent)
                    if (path.is_symlink() or not path.is_file()
                            or sort.file_checksum(path).hex() != expected):
                        raise RuntimeError('Album source audio changed.')
                _validate_library_only_entry(entry, issue, manifest)
                return True
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                continue
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    return False


def is_library_import_verified(issue, entries=None):
    """Skip only imports proven by immutable source and live library checks."""
    try:
        manifest = completion_source_manifest(issue)
        fingerprint = completion_fingerprint(issue['import_name'], _source_rows(issue, manifest), manifest)
        recorded = (entries if entries is not None else _verified_imports()).get(fingerprint)
        if not isinstance(recorded, dict):
            return False
        return _validate_library_only_entry(recorded, issue, manifest)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return False


@_serialized
def record_library_only_import(issue, receipt):
    """Persist a successful import immediately, before required album archiving.

    The staged source stays available until the finished album ZIP verifies.
    """
    if not isinstance(receipt, CommitReceipt) or not receipt:
        raise ValueError('Verified import requires a complete commit receipt.')
    manifest = completion_source_manifest(issue)
    if receipt.source_manifest != manifest:
        raise RuntimeError('Original staged source changed during import.')
    entry = {'album': issue['album'], 'tracks': sorted(issue['tracks']),
             'evidence_version': 2, 'source_manifest': deepcopy(receipt.source_manifest),
             'input_map': deepcopy(receipt.input_map), 'asset_outputs': deepcopy(receipt.asset_outputs),
             'receipt': dict(receipt), 'evidence': review._json_safe(receipt.evidence),
             'status': 'library_verified_archive_optional'}
    _validate_library_only_entry(entry, issue, manifest)
    if completion_source_manifest(issue) != manifest:
        raise RuntimeError('Source changed before import-only receipt publication.')
    identity = completion_fingerprint(issue['import_name'], _source_rows(issue, manifest), manifest)
    entries = _verified_imports()
    previous = entries.get(identity)
    if previous is not None and previous != entry:
        # Do not silently replace a pinned receipt: changed library bytes may
        # represent a user edit, another import, or corruption.
        raise RuntimeError('Existing verified import receipt differs; review required.')
    entries[identity] = entry
    _write_state(_state_path('.verified_imports.json'), {'version': 1, 'entries': entries})
    return identity


def _archive_pending(issue):
    return (issue.get('status') == 'archive_pending'
            or ((issue.get('details') or {}).get('kind') == 'completion'
                and str(issue.get('reason', '')).startswith('Library import verified; archive pending:')))


def _mark_recovery_required(issue):
    issue.update(status='recovery_required', details={'kind': 'recovery_required'},
                 reason='Import receipt cannot verify current source/library files; '
                        'recover missing or changed evidence before retrying.')


def _mark_archive_pending(issue, reason='required album archives not yet verified'):
    if not _archive_pending(issue):
        snapshot = {field: deepcopy(issue[field]) for field in
                    ('details', 'reason', 'error_type') if field in issue}
        if snapshot:
            issue.setdefault('review_evidence_history', []).append(snapshot)
    issue.update(status='archive_pending', details={'kind': 'completion'},
                 reason='Library import verified; archive pending: ' + reason)


def _verify_recording_tags(path, expected):
    metadata = tag.read_track_metadata(path)
    for field, value in expected.items():
        if metadata is None or metadata[field] != (value,):
            raise RuntimeError(f"Recording tag verification failed for {field} on {Path(path).name}.")


def test_album_plan(plan, album, commit=False, auto=False, *, same_batch_receipts=(),
                    preserve_staged_backup=True):
    """Verify a complete working copy and, when requested, publish the tagged album."""
    from ingest.publish import prepare_or_publish
    return prepare_or_publish(sys.modules[__name__], plan, album, commit, auto,
        same_batch_receipts=same_batch_receipts)

# Identify the exact staged files belonging to a review
class CommitReceipt(dict):
    """Legacy destination/hash dict plus explicit, snapshot-bound input evidence."""
    def __init__(self, files=(), *, input_map, source_manifest, asset_outputs=None, evidence=None):
        super().__init__(files)
        self.input_map = deepcopy(input_map)
        self.source_manifest = deepcopy(source_manifest)
        self.asset_outputs = deepcopy(asset_outputs or {})
        self.evidence = deepcopy(evidence or {})


def _safe_component(value):
    return (isinstance(value, str) and value not in ("", ".", "..")
            and Path(value).name == value and "/" not in value and "\\" not in value)


def _source_rows(issue, manifest):
    name = issue["import_name"]
    paths = issue["tracks"]
    if not isinstance(paths, list) or not paths or len(set(paths)) != len(paths):
        raise ValueError("Invalid or duplicate source inventory.")
    rows = []
    for relative in sorted(paths):
        if (not isinstance(relative, str) or "\\" in relative
                or any(part in ("", ".", "..") for part in relative.split("/"))
                or Path(relative).is_absolute() or Path(relative).parts[0] != name):
            raise ValueError("Invalid staged source path.")
        leaf = Path(relative).relative_to(name).as_posix()
        digest = manifest["payload_hashes"].get(leaf)
        if digest is None or Path(leaf).suffix.lower() not in constants.music_file_types:
            raise ValueError("Reviewed source files are unavailable.")
        rows.append([relative, digest])
    return rows


def completion_source_manifest(issue):
    """Full import payload + committed delivery occurrence, not only album audio."""
    name = issue.get("import_name")
    if not _safe_component(name):
        raise ValueError("Invalid import identity.")
    root = Path(tag.staging_folder).absolute()
    stage = root / name
    if root.is_symlink() or stage.is_symlink() or not stage.is_dir():
        raise ValueError("Reviewed source payload is unavailable or unsafe.")
    # Exactly one SHA-256 inventory: validate the provenance record without
    # rehashing, then compare the freshly hashed payload with its pins below.
    # Never trust metadata alone or cache hashes between operations.
    provenance = sort.staging_provenance(name, verify_payload=False)
    if (provenance or {}).get('kind') == 'organized_album':
        import mixie_staging
        mixie_staging.verify_transactions(provenance)
    payload = sort.file_manifest(stage)
    if not payload or (provenance is not None and payload != provenance["payload_hashes"]):
        raise ValueError("Source payload changed since staging.")
    result = {"import_name": name, "payload_hashes": payload, "provenance": provenance}
    _source_rows(issue, result)
    return result


def completion_fingerprint(import_name, tracks, source_manifest=None):
    """One canonical reconstruction for active and held views; None means v1."""
    identity = {"import_name": import_name, "tracks": sorted([list(row) for row in tracks])}
    if source_manifest is not None:
        identity.update(evidence_version=2, source_manifest=source_manifest)
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def review_fingerprint(issue):
    manifest = completion_source_manifest(issue)
    return completion_fingerprint(issue["import_name"], _source_rows(issue, manifest), manifest)


def _state_path(filename):
    root = Path(tag.script_folder)
    destination = root / filename
    if root.is_symlink() or destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise ValueError("Unsafe review/completion state path.")
    return destination


def _write_state(destination, data):
    _state_path(destination.name)
    descriptor, temporary = tempfile.mkstemp(prefix=".mixie-state-", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, ensure_ascii=False, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        _state_path(destination.name)
        os.replace(temporary, destination)
        descriptor = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _original_input_evidence(manifest, bulk, archived):
    name, payload, provenance = manifest["import_name"], manifest["payload_hashes"], manifest["provenance"]
    source_name = provenance["source_name"] if provenance else name
    kind = provenance["source_kind"] if provenance else "directory"
    if kind == "directory":
        prefix = source_name + "/"
        selected = {prefix + relative: digest for relative, digest in payload.items()}
        # Completion proves these original inputs, not that a cumulative archive
        # stopped growing. Purge still independently requires its full snapshots.
        if all(archived.get(key) == digest for key, digest in selected.items()):
            return selected
        if provenance:
            raise RuntimeError("Original folder archive differs from source payload.")
        source_name, kind = f"{name}.zip", "zip"  # Explicit legacy-only fallback.
    digest = archived.get(source_name)
    if digest is None or (provenance and digest != provenance["source_sha256"]):
        raise RuntimeError("Original download is missing or changed in the archive.")
    if kind == "zip":
        with zipfile.ZipFile(bulk) as outer, tempfile.TemporaryFile() as temporary:
            with outer.open(source_name) as stream:
                shutil.copyfileobj(stream, temporary, 1024 * 1024)
            temporary.seek(0)
            if sort.zip_manifest(temporary) != payload:
                raise RuntimeError("Archived original payload differs from completion inputs.")
    elif payload != {source_name: digest}:
        raise RuntimeError("Loose original differs from completion inputs.")
    return {source_name: digest}


def _validate_input_map(entry, issue, manifest):
    mapping, assets, receipt = entry.get("input_map"), entry.get("asset_outputs"), entry.get("receipt")
    if entry.get("source_manifest") != manifest or not isinstance(mapping, dict) or set(mapping) != set(issue["tracks"]):
        raise RuntimeError("Completion source/input mapping is incomplete or changed.")
    if not isinstance(assets, dict) or not assets or not isinstance(receipt, dict):
        raise RuntimeError("Completion asset receipt is incomplete.")
    destinations = set()
    rows = dict(_source_rows(issue, manifest))
    for relative, row in mapping.items():
        if not isinstance(row, dict):
            raise RuntimeError("Invalid completion input row.")
        destination = row.get("destination")
        if (row.get("source_sha256") != rows[relative] or not isinstance(destination, str)
                or destination in destinations or destination in assets
                or Path(destination).suffix.lower() not in constants.music_file_types
                or row.get("destination_sha256") != receipt.get(destination)):
            raise RuntimeError("Completion source/input destination evidence differs.")
        destinations.add(destination)
    if destinations | set(assets) != set(receipt) or any(receipt.get(path) != digest for path, digest in assets.items()):
        raise RuntimeError("Receipt contains unrelated or unaccounted outputs.")


def _validate_completed_entry(entry, issue, manifest):
    if not isinstance(entry, dict):
        raise RuntimeError("Album completion missing.")
    receipt = entry.get("receipt")
    if not isinstance(receipt, dict) or len(receipt) < len(issue["tracks"]) + 1:
        raise RuntimeError("Incomplete album receipt.")
    if entry.get("evidence_version") == 2:
        _validate_input_map(entry, issue, manifest)
    elif entry.get("evidence_version") is not None or manifest["provenance"] is not None:
        raise RuntimeError("Managed sources require version-2 completion input evidence.")
    library = Path(sort.music_library_folder).resolve()
    archives = []
    for name in ("originals_archive", "library_archive"):
        value = entry.get(name)
        if not isinstance(value, str) or Path(value).is_symlink() or not Path(value).is_file():
            raise RuntimeError("Completion archive unavailable or unsafe.")
        archives.append(Path(value))
    original_manifest, library_manifest = (sort.zip_manifest(path) for path in archives)
    original_inputs = _original_input_evidence(manifest, archives[0], original_manifest)
    if entry.get("evidence_version") == 2 and entry.get("originals_inputs") != original_inputs:
        raise RuntimeError("Completed original archive input evidence changed.")
    for destination, digest in receipt.items():
        if not isinstance(destination, str) or not isinstance(digest, str):
            raise RuntimeError("Invalid completion receipt.")
        path = live_library_path(destination)
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(library):
            raise RuntimeError("Unsafe completion destination.")
        relative = Path(destination).relative_to(library).as_posix()
        if sort.file_checksum(path).hex() != digest or library_manifest.get(relative) != digest:
            raise RuntimeError("Completion receipt or library archive changed.")
    return True


def _payload_completion_entry(ledger, name, tracks, payload, provenance) -> dict:
    manifest = {"import_name": name, "payload_hashes": payload, "provenance": provenance}
    issue = {"import_name": name, "tracks": [f"{name}/{relative}" for relative in tracks]}
    rows = _source_rows(issue, manifest)
    entry = ledger.get(completion_fingerprint(name, rows, manifest))
    if entry is not None:
        if not isinstance(entry, dict) or type(entry.get("evidence_version")) is not int or entry["evidence_version"] != 2:
            raise RuntimeError("Version-2 completion evidence cannot fall back to a legacy receipt.")
    elif provenance is None:
        entry = ledger.get(completion_fingerprint(name, rows))
        if isinstance(entry, dict) and any(field in entry for field in ("evidence_version", "input_map", "source_manifest", "asset_outputs")):
            raise RuntimeError("Invalid versioned evidence under a legacy completion identity.")
    if not isinstance(entry, dict):
        raise RuntimeError("Album completion missing.")
    _validate_completed_entry(entry, issue, manifest)
    return entry


def _quarantine_completion_gate(record, ledger):
    """Validate v2 inputs even after held files have been partly/fully deleted.

    Legacy resumptions remain bound to the original hash-pinned ledger/state;
    fresh legacy albums also pass the original per-album verifier below.
    """
    provenance = sort.validate_cleanup_provenance(record)
    name, payload = record["import_name"], record["staged_hashes"]
    manifest = {"import_name": name, "payload_hashes": payload, "provenance": provenance}
    expected = {f"{name}/{path}" for path in payload if Path(path).suffix.lower() in constants.music_file_types}
    covered = set()
    matching = [(key, entry) for key, entry in ledger.items() if isinstance(entry, dict)
                and entry.get("source_manifest") == manifest]
    for key, entry in matching:
        tracks = entry.get("tracks")
        if not isinstance(tracks, list):
            continue  # Malformed history grants nothing; missing coverage still fails closed.
        issue = {"import_name": name, "tracks": tracks}
        try:
            authority = completion_fingerprint(name, _source_rows(issue, manifest), manifest)
        except (ValueError, TypeError, KeyError):
            continue
        if key != authority:
            continue  # Validate authority only after excluding retained historical evidence.
        if type(entry.get("evidence_version")) is not int or entry["evidence_version"] != 2:
            raise RuntimeError("Version-2 quarantine evidence cannot be downgraded to a legacy receipt.")
        _validate_completed_entry(entry, issue, manifest)
        if covered.intersection(tracks):
            raise RuntimeError("Source input is accounted for more than once.")
        covered.update(tracks)
    if (provenance is not None or matching) and covered != expected:
        raise RuntimeError("Quarantined completion input coverage is incomplete.")
    return provenance


def _completed_payload_groups(record, ledger):
    """Use validated v2 input inventories even when original album tags needed repair."""
    name, payload = record["import_name"], record["staged_hashes"]
    provenance = sort.validate_cleanup_provenance(record)
    manifest = {"import_name": name, "payload_hashes": payload, "provenance": provenance}
    groups = {}
    for key, entry in ledger.items():
        if not isinstance(entry, dict) or entry.get("source_manifest") != manifest:
            continue
        tracks = entry.get("tracks")
        if not isinstance(tracks, list):
            continue
        issue = {"import_name": name, "tracks": tracks}
        if key == completion_fingerprint(name, _source_rows(issue, manifest), manifest):
            groups[key] = [Path(path).relative_to(name).as_posix() for path in tracks]
    return groups


# Read records of successfully completed reviews
def load_completed_reviews():
    path = _state_path(".completed_reviews.json")

    if not path.exists():
        return {}

    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("entries"), dict)
    ):
        raise ValueError("Invalid completed-review ledger.")

    return data["entries"]

# Verify a previously completed album before skipping it
def is_review_complete(issue, completed_entries):
    if not completed_entries:
        return False
    try:
        manifest = completion_source_manifest(issue)
        tracks = [Path(relative).relative_to(issue["import_name"]).as_posix() for relative in issue["tracks"]]
        _payload_completion_entry(completed_entries, issue["import_name"], tracks,
                                  manifest["payload_hashes"], manifest["provenance"])
        return True
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, zipfile.BadZipFile):
        return False

# Save a completed review after import and archive verification
@_serialized
def record_completed_review(issue, receipt, originals_zip, library_zip):
    if not isinstance(receipt, CommitReceipt) or not receipt:
        raise ValueError("Completion requires an explicit source/input receipt.")
    source_manifest = completion_source_manifest(issue)
    entry = {"album": issue["album"], "tracks": sorted(issue["tracks"]),
             "evidence_version": 2, "receipt": dict(receipt), "input_map": deepcopy(receipt.input_map),
             "source_manifest": deepcopy(receipt.source_manifest), "asset_outputs": deepcopy(receipt.asset_outputs),
             "evidence": review._json_safe(receipt.evidence),
             "originals_archive": str(originals_zip), "library_archive": str(library_zip)}
    _validate_input_map(entry, issue, source_manifest)

    if not Path(originals_zip).is_file():
        raise ValueError("Originals archive is missing.")

    if not Path(library_zip).is_file():
        raise ValueError("Music Library archive is missing.")

    # Verify both archives against their current source files
    library_root = Path(sort.music_library_folder).resolve()

    live_library = sort.file_manifest(library_root)
    archived_library = sort.zip_manifest(library_zip)

    if archived_library != live_library:
        raise RuntimeError(
            "Music Library archive does not match the library."
        )

    live_originals = sort.file_manifest(sort.inbox_folder)
    archived_originals = sort.zip_manifest(originals_zip)

    for name, checksum in live_originals.items():
        if archived_originals.get(name) != checksum:
            raise RuntimeError(
                f"Original download missing from archive: {name}"
            )

    # Every committed file must match its receipt and archive
    for destination, expected_hash in receipt.items():
        path = live_library_path(destination)

        if (
            path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(library_root)
        ):
            raise RuntimeError(
                f"Invalid completed file: {destination}"
            )

        relative = path.resolve().relative_to(
            library_root
        ).as_posix()

        if (
            live_library.get(relative) != expected_hash
            or archived_library.get(relative) != expected_hash
        ):
            raise RuntimeError(
                f"Completed file failed verification: {relative}"
            )

    entries = load_completed_reviews()
    identity = completion_fingerprint(issue["import_name"], _source_rows(issue, source_manifest), source_manifest)

    entry["originals_inputs"] = _original_input_evidence(source_manifest, originals_zip, archived_originals)
    _validate_completed_entry(entry, issue, source_manifest)
    if completion_source_manifest(issue) != source_manifest:
        raise RuntimeError("Completion inputs changed during archive verification.")
    previous = entries.get(identity)
    if previous is not None and previous != entry:
        history = hashlib.sha256(json.dumps(previous, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        entries.setdefault("history:" + history, previous)
    entries[identity] = entry
    _write_state(_state_path(".completed_reviews.json"), {"version": 1, "entries": entries})

    return identity

# Preserve unresolved reviews and previously approved choices
def _invalidate_stale_choices(issue):
    fields = ("decision", "decisions", "artwork_decision", "manual_fields", "interpretation", "artwork_details", "tag_edits", "review_status", "apply_problem", "chosen_edition", "review_disc_totals", "reopened_offline_review")
    try:
        current = review_fingerprint(issue)
        same = issue.get("source_fingerprint") == current
    except (OSError, ValueError, RuntimeError):
        current, same = None, False
    if not same:
        retired = {field: deepcopy(issue[field]) for field in fields if field in issue}
        if retired:
            issue.setdefault('decision_history', []).append({
                'invalidated_source_fingerprint': issue.get('source_fingerprint'),
                'choices': retired})
        for field in fields:
            issue.pop(field, None)
        issue.pop("source_fingerprint", None)
    elif (issue.get("interpretation") or {}).get("status") == "draft":
        # Legacy reviewers could leave a reviewed label on a postponed draft.
        issue["review_status"] = "needs_review"
    return current, same


def reconcile_review_queue(fresh_issues, *, duplicate_owners=None, checkpoint_only=False, rescanned=()):
    checkpoint_only = checkpoint_only or _review_checkpoint.get()
    previous_issues = load_review_queue()
    rescanned = set(rescanned) if not checkpoint_only else set()
    duplicate_owners = duplicate_owners or {}
    if duplicate_owners:
        preserved = []
        for old in previous_issues:
            owner = duplicate_owners.get(old.get('import_name'))
            if owner is None:
                preserved.append(old)
                continue
            if any(old.get(field) for field in ('decisions', 'decision', 'manual_fields',
                            'artwork_decision', 'tag_edits', 'interpretation')) or old.get('review_status') == 'reviewed':
                raise RuntimeError('Duplicate has existing saved review choices; reconcile them before consolidation.')
            # Only stale, entirely unapproved duplicate diagnostics are retired.
        previous_issues = preserved
    identity = lambda issue: (issue["import_name"], tuple(sorted(issue["tracks"])))
    previous = {identity(issue): issue for issue in previous_issues}
    combined = [deepcopy(issue) for issue in fresh_issues]
    seen = {identity(issue) for issue in combined}
    for old in previous_issues:
        # A completed fresh scan replaces old diagnostic status. Historical
        # decisions are preserved below when bound to exactly the same source;
        # old failures do not reappear as newly confirmed problems.
        if identity(old) not in seen and identity(old) not in rescanned:
            combined.append(deepcopy(old))
            seen.add(identity(old))
    completed, pending = ({} if checkpoint_only else load_completed_reviews()), []
    import_only = (_verified_imports() if _import_first_enabled() and not checkpoint_only else {})
    import reviewing.session as mixie_review_session
    for entry in import_only.values():
        manifest = entry.get('source_manifest') or {}
        name, tracks = manifest.get('import_name'), entry.get('tracks')
        if not sort._safe_name(name) or not isinstance(tracks, list) or not tracks:
            raise ValueError('Invalid source identity in import receipt; reconciliation stopped safely.')
        issue = {'import_name': name, 'album': entry['album'], 'tracks': list(tracks)}
        # Only a CURRENT verified import can create archive-pending work.
        # Stale/absent receipt evidence belongs to recovery logs and history,
        # never the human metadata review queue.
        if mixie_review_session.fresh.get() and not all((Path(tag.staging_folder)/p).is_file() for p in tracks):
            continue
        if identity(issue) not in seen and is_library_import_verified(issue, import_only):
            _mark_archive_pending(issue)
            combined.append(issue)
            seen.add(identity(issue))
    for issue in combined:
        if import_only:
            import mixie_finalizer
            if mixie_finalizer.is_album_finalized(sys.modules[__name__], issue):
                if ((issue.get('details') or {}).get('phase') == 'source_cleanup'
                        and os.path.lexists(Path(tag.staging_folder) / issue['import_name'])):
                    pending.append(issue)
                    continue
                print(f"Previously archived and verified: {issue['album']}")
                continue
            if is_library_import_verified(issue, import_only):
                _mark_archive_pending(issue)
                print(f"Previously imported; archive verification pending: {issue['album']}")
            # A stale receipt does NOT override the actual Pass-1/2/3 scan
            # result. It is an independent archive/library recovery issue.
        old = previous.get(identity(issue))
        if old is not None:
            # Preserve deliberate queue membership and opt-outs. Changed choices invalidate the stamp.
            if 'apply_queue' in old:
                issue.setdefault('apply_queue', deepcopy(old['apply_queue']))
            # Historical diagnostics remain evidence even after choices go stale.
            history = deepcopy(old.get("review_evidence_history", []))
            if any(old.get(field) != issue.get(field) for field in ("details", "artwork_details")):
                snapshot = {field: deepcopy(old[field]) for field in
                            ("details", "artwork_details", "reason", "error_type", "apply_problem", "source_fingerprint")
                            if field in old}
                if snapshot and snapshot not in history:
                    history.append(snapshot)
            for snapshot in issue.get("review_evidence_history", []):
                if snapshot not in history:
                    history.append(deepcopy(snapshot))
            if history:
                issue["review_evidence_history"] = history
            prior = deepcopy(old)
            _current, same = _invalidate_stale_choices(prior)
            for retired in prior.get('decision_history', []):
                history = issue.setdefault('decision_history', [])
                if retired not in history:
                    history.append(deepcopy(retired))
            if same:
                for field in ("decision", "decisions", "artwork_decision", "manual_fields", "interpretation",
                              "artwork_details", "source_fingerprint", "tag_edits", "review_status", "apply_problem", "chosen_edition"):
                    if field in old:
                        issue[field] = deepcopy(old[field])
        _invalidate_stale_choices(issue)
        if checkpoint_only:
            # Preserve source-bound pending work during a batch without rehashing
            # immutable album archives. A full proof runs at the batch boundary.
            pending.append(issue)
        elif is_review_complete(issue, completed):
            print(f"Previously completed: {issue['album']}")
        else:
            pending.append(issue)
    return pending


def _queued_album_claims(issues):
    """Retain known sibling ownership without rescanning or trusting source tags."""
    root = Path(tag.staging_folder)
    albums = {}
    for index, issue in enumerate(issues):
        name, tracks = issue.get('import_name'), issue.get('tracks')
        if not sort._safe_name(name) or not isinstance(tracks, list) or not tracks:
            raise ValueError('Invalid queued source claim; archive recovery stopped safely.')
        if any(not isinstance(relative, str) or '\\' in relative
               or any(part in ('', '.', '..') for part in relative.split('/'))
               or Path(relative).is_absolute() or Path(relative).parts[0] != name
               for relative in tracks):
            raise ValueError('Queued source claim crosses its import boundary.')
        if (root / name).is_dir():
            albums[(name, f'queued:{index}')] = {
                'album': issue['album'], 'tracks': [{'path': root / relative} for relative in tracks]}
    return albums


@_serialized
def finalize_verified_imports(*, allow_source_cleanup=False):
    """Recover required album archives from receipts, without another ingestion."""
    import mixie_finalizer
    import mixie_archive_layout as layout
    old_store = not layout.active(archive.backup_folder)
    if allow_source_cleanup and old_store:
        # Only the explicit recovery command can finish an already journaled v1
        # cleanup. New archive work below always uses artist directories.
        finish_prior_cleanup_before_ingest(allow_source_cleanup=True)
    claims = _queued_album_claims(load_review_queue())
    # Reconciling an absent, already completed legacy album is read-only with
    # respect to archive storage. Archive repair has its own offline entry point.
    if (not old_store or mixie_finalizer._state()['active'] is not None
            or mixie_finalizer._recover_verified_albums(sys.modules[__name__], claims, _verified_imports())):
        _prepare_artist_archives()
    with mixie_finalizer.observed_archives() as proofs:
        count, problems = mixie_finalizer.finish_verified_albums(
            sys.modules[__name__], claims, allow_source_cleanup=allow_source_cleanup)
    if allow_source_cleanup:
        if sort.clean_album_layout():
            import mixie_staging
            mixie_staging.update_browser(existing_only=True)
        print(f"Verified source deliveries retired this pass: {len(proofs['purged'])}")
        if proofs.get('album_folders'):
            print(f"Verified album folders cleared from shared downloads: {len(proofs['album_folders'])}")
    pending = reconcile_review_queue([])
    save_review_queue(pending)
    print(f'Newly verified album ZIPs: {count}')
    for problem in problems:
        print(f'Archive/source retention: {problem}')
    if not allow_source_cleanup:
        print('Source cleanup not authorized; Inbox and staging were retained.')
    print(f'Remaining pending albums: {len(pending)}')
    return count, problems


def _pending_retry_has_user_choices(issue):
    """Keep an owner's saved decisions out of unattended automatic retries.

    An unapproved *draft* is only a worklist, not an approval. Preserve it in
    review history, but permit fresh independent verification of the source.
    """
    if issue.get("review_status") == "reviewed":
        return True
    if any(issue.get(field) for field in (
        "decision", "decisions", "artwork_decision", "manual_fields", "tag_edits"
    )):
        return True
    interpretation = issue.get("interpretation") or {}
    return bool(interpretation and (
        interpretation.get("user_approved") is True or
        interpretation.get("status") not in (None, "draft")
    ))


def _pending_retry_diagnostic(issue, error, fingerprint):
    """Update only diagnostics; reconciliation preserves human decisions/history."""
    result = deepcopy(issue)
    details = deepcopy(error.details) if isinstance(
        error, (review.AlbumReviewRequired, review.LibraryFileConflict, ProviderUnavailable)
    ) else {}
    if isinstance(error, tag.MetadataConflictError):
        details = {
            "kind": "metadata_conflict", "field": error.field,
            "existing_values": error.existing, "reference_value": error.expected,
            "track": Path(error.path).name, "path": error.path,
        }
    elif isinstance(error, ArtworkReviewRequired):
        details = {"kind": "artwork_conflict", "candidates": error.candidates,
                   "release_ids": error.release_ids}
    elif isinstance(error, tag.RequiredMetadataReview):
        details = {"kind": "required_metadata", "fields": error.fields}
    elif not details:
        provider = lookup.provider_error_evidence("musicbrainz", error)
        if provider.get("retryable"):
            details = {"kind": "provider_unavailable", "retryable": True,
                       "provider_errors": [provider]}
        else:
            details = {"kind": "retry_error", "retryable": False}
    result.update(
        details=review._json_safe(details), reason=str(error),
        error_type=type(error).__name__,
        status="provider_unavailable" if details.get("retryable") else "needs_review",
        source_fingerprint=fingerprint,
        review_status="needs_review",
    )
    # The draft remains saved, never silently promoted to user approval.
    return result


def _save_pending_retry_diagnostic(refreshed):
    """Checkpoint one unchanged, unapproved pending issue; never audit the whole library.

    The authoritative finalizer still performs full source/receipt/archive
    verification before a queue entry is removed or a physical source purged.
    This fast diagnostic path cannot confer any new completion or cleanup proof.
    """
    key = (refreshed.get('import_name'), tuple(sorted(refreshed.get('tracks') or ())))
    queue = load_review_queue()
    positions = [i for i, previous in enumerate(queue)
                 if (previous.get('import_name'), tuple(sorted(previous.get('tracks') or ()))) == key]
    if len(positions) != 1:
        raise RuntimeError('Pending retry issue is missing or duplicated; refuse to overwrite review queue.')
    index = positions[0]
    prior = queue[index]
    if _pending_retry_has_user_choices(prior):
        raise RuntimeError('Saved user review choices changed; refuse to overwrite review queue.')
    history = deepcopy(prior.get('review_evidence_history') or [])
    if any(prior.get(field) != refreshed.get(field) for field in ('details', 'artwork_details')):
        snapshot = {field: deepcopy(prior[field]) for field in (
            'details', 'artwork_details', 'reason', 'error_type', 'apply_problem', 'source_fingerprint'
        ) if field in prior}
        if snapshot and snapshot not in history:
            history.append(snapshot)
    for snapshot in refreshed.get('review_evidence_history') or ():
        if snapshot not in history:
            history.append(deepcopy(snapshot))
    if history:
        refreshed = deepcopy(refreshed)
        refreshed['review_evidence_history'] = history
    queue[index] = refreshed
    save_review_queue(queue)


def confirm_pending_cue(album_name, filename, digest, heard, rejected):
    """Save one deliberately auditioned, source-bound cue label without importing the album."""
    if (not _safe_component(filename) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        raise ValueError('Supply an exact filename and its full lowercase SHA-256.')
    issues = [issue for issue in load_review_queue() if issue['album'] == album_name
              and not _pending_retry_has_user_choices(issue) and not _archive_pending(issue)]
    if len(issues) != 1:
        raise ValueError('A unique, active pending album without saved edits is required.')
    issue = issues[0]
    manifest = completion_source_manifest(issue)
    stage = Path(tag.staging_folder)
    tracks = [tag.read_track_metadata(stage / name) for name in issue['tracks']]
    if not tracks or any(row is None for row in tracks):
        raise ValueError('A source track could not be read.')
    group = {'album':album_name, 'tracks':tracks}
    cues = mixie_cue.album_tracks(group, manifest, album_asset_root(group))
    matches = [path for path in cues if path.name == filename]
    if len(matches) != 1:
        raise ValueError('The requested file must have one position in a complete, verified supplied cue.')
    path = matches[0]
    decision = mixie_cue.listening_record(path, cues[path], manifest, heard, rejected)
    if decision['sha256'] != digest:
        raise ValueError('Audio SHA-256 differs from the auditioned file. No confirmation saved.')
    mixie_cue.listening_confirmation(decision, save=True)
    print(f"Listening confirmation saved for {filename} at {cues[path]['disc']}/{cues[path]['number']}. Music retained.")
    return decision


def keep_pending_purchase(album_name, filename, source_sha, library_relative):
    """Pin an owner's choice for one repeat purchase. No music, archive or queue writes."""
    import mixie_album_purchase as purchase
    relative = Path(library_relative)
    if (not _safe_component(filename) or not re.fullmatch(r'[0-9a-f]{64}',source_sha)
            or relative.is_absolute() or '..' in relative.parts or len(relative.parts) < 2):
        raise ValueError('Provide the exact source filename, checksum and relative library path.')
    issues = [i for i in load_review_queue() if i.get('album') == album_name and len(i.get('tracks',())) == 1
              and not _pending_retry_has_user_choices(i) and not _archive_pending(i)]
    if len(issues) != 1:
        raise ValueError('A unique active single-track purchase without pending edits is required.')
    issue = issues[0]
    manifest = completion_source_manifest(issue)
    source = Path(tag.staging_folder)/issue['tracks'][0]
    target = Path(sort.music_library_folder)/relative
    sort._safe_directory(target.parent)
    if source.name != filename or target.is_symlink() or not target.is_file():
        raise ValueError('The requested library file or staged purchase could not be verified.')
    if not manifest.get('provenance') or sort.file_checksum(source).hex() != source_sha or (
            manifest['payload_hashes'].get(source.relative_to(Path(tag.staging_folder)/issue['import_name']).as_posix()) != source_sha):
        raise ValueError('The purchased original differs from the supplied SHA-256.')
    incoming, owned = tag.read_track_metadata(source), tag.read_track_metadata(target)
    if not owned or not incoming or not purchase.same_purchase_slot(owned,incoming):
        raise ValueError('The two tracks must share the credited title, artist, album and slot.')
    record = purchase.keep_library_record(source,source_sha,target,sort.file_checksum(target).hex())
    purchase.keep_library_choice(record,save=True)
    print(f'Purchase choice saved for {filename}. Keep the library copy. Verified ingest will remove the incoming copy without a backup.')
    return record


def inspect_pending_sources(album_names=()):
    """Read the selected pending files and compare existing purchases without any provider calls."""
    import mixie_album_purchase as purchase
    selected = {tag._normalize_label(n) for n in album_names}
    seen = set()
    for issue in load_review_queue():
        album = issue['album']
        key = tag._normalize_label(album)
        if selected and key not in selected:
            continue
        seen.add(key)
        print(f"\n{album} | local inspection")
        name = issue['import_name']
        if not _safe_component(name):
            raise ValueError('Unsafe pending import name.')
        stage = sort._safe_directory(tag.staging_folder)
        sort._safe_directory(stage / name)
        paths, rows = [], []
        for ref in issue['tracks']:
            rel = Path(ref)
            if rel.is_absolute() or '..' in rel.parts or len(rel.parts) < 2 or rel.parts[0] != name:
                raise ValueError('Unsafe pending source path.')
            path = stage / rel
            sort._safe_directory(path.parent)
            if path.is_symlink() or not path.is_file() or path.suffix.casefold() not in constants.music_file_types:
                raise ValueError('The queued audio file is unavailable.')
            row = tag.read_track_metadata(path)
            if row is None:
                print(f'  Unreadable source tags in {path.name!r}')
                continue
            paths.append(path)
            rows.append(row)
        if not rows:
            continue
        group = {'album':album,'tracks':rows}
        local_root = Path(os.path.commonpath([p.parent for p in paths]))
        provenance = sort.staging_provenance(name,verify_payload=False)
        manifest = {'import_name':name,'payload_hashes':(provenance or {}).get('payload_hashes') or {},
                    'provenance':provenance}
        cues = mixie_cue.album_tracks(group, manifest, local_root)
        print(f'  {len(rows)} readable files. {len(cues)} positions bound to complete supplied cues.')
        saved = {r['path']:r for r in (issue.get('details') or {}).get('tracks',())
                 if isinstance(r, dict) and isinstance(r.get('path'),str)}
        for path, row in zip(paths, rows):
            hints = []
            for field in ('title','artist','album','album_artist'):
                raw = row.get(field) or ()
                if len(raw) != 1 or not raw[0].strip():
                    hints.append(f"{field}={raw!r}")
            prior = saved.get(path.relative_to(stage).as_posix(),{})
            candidate = (prior.get('details') or {}).get('title') if prior.get('status') == 'preliminary_match' else None
            # Also show independent names with missing cached evidence when a
            # source tag and its filename disagree. Neither asserts audio identity.
            title = (row.get('title') or ('',))[0]
            if title and mixie_cue.file_key(path.stem) != mixie_cue.name_key(title):
                hints.append(f'title={title!r}')
            if candidate and (not title or not recording_tags.same_song_label(title, candidate)):
                hints.append(f'saved fingerprint={candidate!r}')
            cue = cues.get(path)
            if hints and cue:
                hints.append(f"cue={cue['title']!r} ({cue['disc']}/{cue['number']})")
            if hints:
                print(f'  {path.name!r}: ' + ', '.join(hints))
        if len(rows) != 1:
            continue
        row, path = rows[0], paths[0]
        artist = _suggest_album_artist(rows) or next(iter(row.get('artist') or ()),None)
        if not artist:
            continue
        library = sort._safe_directory(sort.music_library_folder,missing_ok=True)
        parent = sort._safe_directory(library / sort.safe_path_part(artist) / sort.safe_path_part(album),missing_ok=True)
        if not parent.is_dir():
            continue
        owned_tracks = 0
        disc_totals = {}
        for other in parent.rglob('*'):
            if other.suffix.casefold() not in constants.music_file_types:
                continue
            sort._safe_directory(other.parent)
            if other.is_symlink() or not other.is_file():
                raise ValueError('Unsafe library audio path.')
            old = tag.read_track_metadata(other)
            if not old:
                continue
            owned_tracks += 1
            disc = tag.parse_disc_number(old['disc_number'])[0] or 1
            disc_totals.setdefault(disc, set()).update(tag.get_track_totals(old))
            song = next(iter(old.get('title') or ()), '')
            same_title = recording_tags.same_song_label(song, (row.get('title') or ('',))[0])
            if not same_title and mixie_cue.file_key(path.stem) != mixie_cue.file_key(other.stem):
                continue
            print(f'  Library comparison with {other.name!r}')
            for field in ('title','artist','album_artist','album','track_number','track_total'):
                if row[field] != old[field]:
                    print(f'    {field}: purchase {row[field]!r}, library {old[field]!r}')
            comparison = purchase.compare_recordings(path,other)
            print(f"    {purchase.describe_comparison(comparison)} | purchase {purchase._audio_format(path)} | library {purchase._audio_format(other)}")
        if owned_tracks:
            totals = ', '.join(f"disc {d}: {', '.join(map(str,sorted(values))) or 'unspecified'}"
                               for d, values in sorted(disc_totals.items()))
            print(f"  Existing album has {owned_tracks} readable track(s). Stated totals by disc: {totals}.")
    if selected - seen:
        print('  Names absent from the active queue: ' + ', '.join(sorted(selected - seen)))
    print('Local inspection finished. No music, receipts or queue entries were written.')


def retry_pending_albums(*, preview_only=False, allow_source_cleanup=False, album_names=(), selected_issue=None):
    """Recheck exact queued albums using the verified album-first automatic path.

    No Inbox restaging, source cleanup, silent human approval or broader catalog
    import. Missing/changed sources, edited reviews and uncertain versions defer.
    Successful imports use normal receipt/archive finalization; only verified
    archived albums leave the persistent queue.
    """
    if preview_only and allow_source_cleanup:
        raise ValueError("A pending-album dry check cannot authorize source cleanup.")
    if album_names and not preview_only:
        raise ValueError("Selecting pending albums by name requires --check-pending.")
    if not preview_only:
        _prepare_artist_archives()
        finish_prior_cleanup_before_ingest(allow_source_cleanup=allow_source_cleanup)
    queue = load_review_queue()
    candidates = [issue for issue in queue if issue.get("status") != "archive_pending"
                  and not is_library_import_verified(issue)]
    if selected_issue is not None:
        candidates = [r for r in candidates if r['import_name'] == selected_issue['import_name']
                      and set(r['tracks']) == set(selected_issue['tracks'])]
        if len(candidates) != 1:
            raise ValueError('The selected file review has changed. Reopen Review.')
    if album_names:
        selected = {tag._normalize_label(name) for name in album_names}
        available = {tag._normalize_label(issue.get('album', '')) for issue in candidates}
        missing = selected - available
        if missing:
            raise ValueError("Album absent from the active pending queue: " + ", ".join(sorted(missing)))
        candidates = [issue for issue in candidates if tag._normalize_label(issue['album']) in selected]
    print(f"Pending album recheck: {len(candidates)} album(s); "
          f"mode={'verify only' if preview_only else 'verify and import'}")
    if not candidates:
        if not preview_only:
            finalize_verified_imports(allow_source_cleanup=allow_source_cleanup)
        return {"attempted": 0, "verified": 0, "deferred": 0, "protected": 0}
    api_key = get_acoustid_client_key()
    if not api_key:
        raise ValueError("AcoustID client key is not configured; pending albums remain unchanged.")
    grouped = tag.group_staged_albums()
    by_identity = {}
    for (name, _), album in grouped.items():
        claim = _album_issue(album)
        identity = (name, tuple(sorted(claim["tracks"])))
        by_identity.setdefault(identity, []).append(album)

    stats = {"attempted": 0, "verified": 0, "deferred": 0, "protected": 0}
    # Retain every old row until normal finalizer proves import AND two archives.
    for ordinal, issue in enumerate(candidates, 1):
        label = str(issue.get("album", "Untitled"))
        print(f"\nPending {ordinal}/{len(candidates)}: {label}")
        if _pending_retry_has_user_choices(issue):
            stats["protected"] += 1
            print("  Saved user review choices exist; use Review Manager to apply or revise them.")
            continue
        identity = (issue.get("import_name"), tuple(sorted(issue.get("tracks") or ())))
        matches = by_identity.get(identity, [])
        if len(matches) != 1:
            stats["deferred"] += 1
            print("  Staged album missing or ambiguous. Existing review retained.")
            continue
        try:
            current = review_fingerprint(issue)
        except (OSError, ValueError, RuntimeError) as error:
            stats["deferred"] += 1
            print(f"  Source evidence unavailable: {error}; existing review retained.")
            continue
        if issue.get("source_fingerprint") not in (None, current):
            stats["deferred"] += 1
            print("  Source fingerprint differs from saved review; recovery/review required.")
            continue
        stats["attempted"] += 1
        album = matches[0]
        try:
            # Crucial: saved-review testing normally uses manual (non-auto)
            # mode. A fresh unattended retry must use the independent album
            # cohort/edition/credit checks from the actual Auto-Ingest path.
            plan = preview_album(album, api_key, auto_mode=True)
            if current != review_fingerprint(issue):
                raise ValueError("Staged album changed while it was being verified.")
            receipt = test_album_plan(plan, album, commit=not preview_only,
                                      auto=True, preserve_staged_backup=False)
            if not preview_only and not receipt:
                raise ValueError("Working-copy verification did not complete.")
            if not preview_only:
                if not _import_first_enabled():
                    raise ValueError("Pending retry requires verified import-first archival mode.")
                record_library_only_import(_album_issue(album), receipt)
            stats["verified"] += 1
            print("  Working copy verified" + ("; required archives still pending." if not preview_only else "; no files imported."))
        except (Exception, KeyboardInterrupt) as error:
            # User cancellation is saved by the runner's finally-style ledger;
            # unlike a generic error, interruption must stop the batch.
            stats["deferred"] += 1
            print(f"  Still needs review: {error}")
            review.show_track_problems(getattr(error, "details", None))
            if not preview_only:
                try:
                    stable = (current == review_fingerprint(issue))
                except (OSError, ValueError, RuntimeError):
                    stable = False
                if stable:
                    refreshed = _pending_retry_diagnostic(issue, error, current)
                else:
                    # Failed checks against changed bytes have NO authority.
                    # Preserve old review history, but don't pin provider or
                    # source interpretations to a new, unverified payload.
                    refreshed = deepcopy(issue)
                    refreshed.update(
                        details={"kind": "source_changed"},
                        reason="Source changed during automatic retry; inspect staging and re-review.",
                        status="needs_review", review_status="needs_review",
                        source_fingerprint=None)
                # Persist this exact existing issue without rehashing every
                # previously archived delivery after EACH unrelated failure.
                # The full verified archive/queue reconciliation still runs
                # once at batch completion; saved choices are never discarded.
                _save_pending_retry_diagnostic(refreshed)
            if isinstance(error, KeyboardInterrupt):
                print("  Interrupted; originals and previous decisions remain protected.")
                break

    if not preview_only:
        if selected_issue is None:
            finalize_verified_imports(allow_source_cleanup=allow_source_cleanup)
        elif stats['verified']:
            current_queue = load_review_queue()
            selected = next(row for row in current_queue if row['import_name'] == selected_issue['import_name']
                            and set(row['tracks']) == set(selected_issue['tracks']))
            finalize_reviewed_album(selected, current_queue, allow_source_cleanup=allow_source_cleanup, backup_only=True)
    print("\nPending retry results: " + ", ".join(f"{name}={value}" for name, value in stats.items()))
    if allow_source_cleanup:
        print("Verified, fully accounted source deliveries may now be cleaned; unresolved shared deliveries remain protected.")
    else:
        print("No source cleanup was authorized. Unresolved albums remain in review.")
    return stats


def _retire_absent_review_issues(issues):
    """Retire queue entries whose entire audio inventory left active staging.

    Never interpret an absent source as permission to alter library, original
    backups or import receipts.  Preserve retired decisions in a separate,
    durable history.  A partial/malformed/symlinked inventory remains visible
    for recovery instead of being discarded.
    """
    if not issues:
        return issues
    root = Path(tag.staging_folder).absolute()
    try:
        imports = _verified_imports()
    except (OSError, ValueError, RuntimeError, TypeError):
        # An unreadable receipt ledger is a recovery problem, not proof that
        # a source was never imported. Fail closed on automatic retirement.
        return issues
    active, retired = [], []
    for issue in issues:
        name, tracks = issue.get('import_name'), issue.get('tracks')
        if (not sort._safe_name(name) or not isinstance(tracks, list) or not tracks
                or any(not isinstance(rel, str) or '\\' in rel
                       or Path(rel).is_absolute() or len(Path(rel).parts) < 2
                       or Path(rel).parts[0] != name
                       or any(part in ('', '.', '..') for part in Path(rel).parts)
                       for rel in tracks)):
            active.append(issue)
            continue
        # An import-only receipt does not make an absent audio album an active
        # metadata review. Its own ledger remains available to archive recovery.
        def present_or_unsafe(relative):
            current = root
            for part in Path(relative).parts:
                current = current / part
                if current.is_symlink():
                    return True  # Never retire an unsafe linked path silently.
            return os.path.lexists(current)
        if any(present_or_unsafe(rel) for rel in tracks):
            active.append(issue)
            continue
        retired.append(deepcopy(issue))
    import reviewing.session as mixie_review_session
    if not retired or mixie_review_session.fresh.get():
        return active
    history_path = _state_path('.retired_reviews.json')
    if history_path.exists():
        with history_path.open('r', encoding='utf-8') as reader:
            history = json.load(reader)
        if (not isinstance(history, dict) or history.get('version') != 1
                or not isinstance(history.get('issues'), list)):
            raise ValueError('Retired review history is invalid; active queue retained.')
    else:
        history = {'version': 1, 'issues': []}
    known = {(row.get('import_name'), tuple(row.get('tracks') or ()))
             for row in history['issues'] if isinstance(row, dict)}
    for issue in retired:
        identity = (issue['import_name'], tuple(issue['tracks']))
        if identity not in known:
            history['issues'].append(issue)
            known.add(identity)
    # Persist the recovery copy before removing anything from the live queue.
    _write_state(history_path, history)
    print(f'  Retired {len(retired)} absent album review(s) from active queue; '
          'saved their history for recovery.')
    return active


# Save unresolved albums for review after ingestion
_sync_reviews = ContextVar("sync_reviews", default=None)


def save_review_queue(issues):
    preserved = _sync_reviews.get()
    if preserved:
        # A device handoff owns only its newly staged downloads. Existing
        # approvals survive even if an intermediate checkpoint is interrupted.
        issues = [i for rows in preserved.values() for i in rows] + [i for i in issues if i['import_name'] not in preserved]
    destination = _state_path(".needs_review.json")
    import reviewing.session as mixie_review_session
    _write_state(destination, {"version": 1, "issues": [mixie_review_session.pack(review._json_safe(row)) for row in issues]})
    return destination


# Load unresolved albums from the persistent review queue
def load_review_queue():
    destination = _state_path(".needs_review.json")

    if not destination.exists():
        return []

    with destination.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("issues"), list)
    ):
        raise ValueError("Invalid review queue format.")

    import reviewing.session as mixie_review_session
    return [mixie_review_session.unpack(row) for row in data["issues"]]

# Ask the user to approve a local album cover
def _approval_fingerprint(issue):
    current = review_fingerprint(issue)
    if issue.get("source_fingerprint") is not None and issue["source_fingerprint"] != current:
        _invalidate_stale_choices(issue)
        print("Source payload changed; previous approvals and drafts were invalidated.")
    return current


def choose_artwork_resolution(issue):
    from reviewing.terminal import choose_artwork_resolution
    return choose_artwork_resolution(sys.modules[__name__], issue)

# Ask for missing or disputed date/genre in one consolidated review.
def choose_required_metadata_resolution(issue):
    from reviewing.terminal import choose_required_metadata_resolution
    return choose_required_metadata_resolution(sys.modules[__name__], issue)

def _uniform_album_metadata_paths(issue, field, existing, selected_path):
    from reviewing.terminal import _uniform_album_metadata_paths
    return _uniform_album_metadata_paths(sys.modules[__name__], issue, field, existing, selected_path)


# Ask the user to resolve a metadata disagreement
def choose_metadata_resolution(issue):
    from reviewing.terminal import choose_metadata_resolution
    return choose_metadata_resolution(sys.modules[__name__], issue)

# Test a saved review decision without committing to the library
@_serialized
def test_review_decision(issue, commit=False, *, check_destinations=False):
    decision = _issue_decisions(issue) or None
    interpretation = issue.get("interpretation")
    if isinstance(interpretation, dict) and interpretation.get("status") == "draft":
        interpretation = None  # Retain the draft, but retry automatic checks without treating it as approval.
    artwork_decision = issue.get("artwork_decision")
    manual_fields = issue.get("manual_fields")
    chosen_tag_edits = issue.get("tag_edits")
    approved_source = issue.get("source_fingerprint")
    current_source = review_fingerprint(issue)

    if (
        (decision is not None or artwork_decision is not None or manual_fields or chosen_tag_edits or interpretation is not None)
        and approved_source != current_source
    ):
        raise ValueError(
            "Original audio changed since approval. Review again."
        )

    if decision is not None:
        _decision_list(decision)
    if artwork_decision is not None:
        if artwork_decision.get("status") != "pending_application":
            raise ValueError("Artwork decision needs fresh approval.")

    staging_root = tag.staging_folder.resolve()
    expected_tracks = {
        (staging_root / relative).resolve()
        for relative in issue["tracks"]
    }

    if not expected_tracks or any(
        not path.is_relative_to(staging_root)
        for path in expected_tracks
    ):
        raise ValueError("Review contains invalid staging paths.")

    matches = [
        album
        for (import_name, _), album
        in tag.group_staged_albums().items()
        if import_name == issue["import_name"]
        and {
            Path(track["path"]).resolve()
            for track in album["tracks"]
        } == expected_tracks
    ]

    if len(matches) != 1:
        raise ValueError("Cannot uniquely identify the staged album.")

    api_key = get_acoustid_client_key() if interpretation is None else None
    if not api_key and interpretation is None:
        raise ValueError("AcoustID key is not configured.")

    album = matches[0]

    plan = preview_album(
        album,
        api_key,
        reviewed_decision=decision,
        artwork_decision=issue.get("artwork_decision"),
        manual_fields=manual_fields,
        interpretation=interpretation, tag_edits=chosen_tag_edits
    )
    if current_source != review_fingerprint(issue):
        raise ValueError("Source changed while revalidating review approval.")

    if commit:
        with terminal.compact_operation(f"Verifying and importing {album['album']}", root=tag.script_folder):
            receipt = test_album_plan(plan, album, commit=True, auto=True)
    else:
        receipt = test_album_plan(plan, album, commit=False, auto=check_destinations)

    if commit:
        if receipt is None:
            print("\nReviewed import was not completed.")
        else:
            print("\nReviewed album imported and verified.")
            print('Required album archive finalization is still pending; sources remain protected.')
    else:
        print("\nReviewed metadata passed working-copy verification.")
        print("Music Library and staged originals remain unchanged.")

    if check_destinations and not commit:
        return plan.get('_review_keeps_library_tags', [])
    return receipt

# Import a reviewed album, verify archives, and retire its review
@_serialized
def finalize_reviewed_album(issue, issues, *, allow_source_cleanup=False, backup_only=False, report_cleanup=None):
    _prepare_artist_archives()
    finish_prior_cleanup_before_ingest(allow_source_cleanup=allow_source_cleanup)
    import_first = _import_first_enabled()
    # A restart after a failed archive must not re-identify or import the album.
    already_imported = import_first and is_library_import_verified(issue)
    if (backup_only and import_first and not already_imported and allow_source_cleanup
            and not os.path.lexists(Path(tag.staging_folder) / issue['import_name'])
            and sort._is_sha256(issue.get('source_fingerprint'))):
        # A resumed cleanup can retire the stage before the review queue write.
        # Require this review's exact archived occurrence before completing it.
        import mixie_finalizer
        already_imported = mixie_finalizer.is_album_finalized(
            sys.modules[__name__], issue, expected_fingerprint=issue['source_fingerprint'])
    if backup_only and not already_imported:
        raise ValueError('Library files or staged tracks changed since import. Rescan this album before retrying its backup.')
    receipt = None if already_imported else test_review_decision(issue, commit=True)
    if not already_imported and receipt is None:
        print("Import cancelled. Album remains in review.")
        return False

    if import_first:
        if receipt is not None:
            record_library_only_import(issue, receipt)
        import mixie_finalizer
        terminal.mixie_events.emit('backup_start', album=issue['album'], tracks=len(issue['tracks']), review=True)
        terminal.mixie_events.emit('stage', label='Verifying library backup')
        import mixie_progress
        with mixie_progress.task(issue['album'],'Album backup'), mixie_finalizer.observed_archives() as proofs:
            _archived, problems = mixie_finalizer.finish_verified_albums(
                sys.modules[__name__], _queued_album_claims([issue]),
                allow_source_cleanup=allow_source_cleanup, selected_only=True)
        for problem in problems:
            print(f'Archive/source retention: {problem}')
        if not mixie_finalizer.is_album_finalized(sys.modules[__name__], issue):
            _mark_archive_pending(issue, '; '.join(problems) or 'finalization proof incomplete')
            save_review_queue(issues)
            print('Import verified. The album remains queued until its library backup verifies.')
            return False
        blocking = [p for p in problems if not p.endswith((mixie_finalizer.SHARED_UNRESOLVED,
                                                           mixie_finalizer.SHARED_UNCLAIMED))]
        if allow_source_cleanup and blocking:
            _mark_archive_pending(issue)
            issue['details']['phase'] = 'source_cleanup'
            issue['reason'] = 'Library and backups verified. Source cleanup pending. ' + str(blocking[0])
            save_review_queue(issues)
            print(issue['reason'])
            return False
        remaining = [entry for entry in issues if entry is not issue]
        save_review_queue(remaining)
        issues[:] = remaining
        import ingest.ownership as mixie_release_ownership
        mixie_release_ownership.consolidate_library(proofs['library_folders'])
        print(f"\nReview completed; import and album archives verified: {issue['album']}")
        if allow_source_cleanup:
            import mixie_staging
            if sort.clean_album_layout():
                mixie_staging.update_browser(existing_only=True)
            cleanup_note = _review_cleanup_note(issue, problems)
        else:
            cleanup_note = 'Inbox and staging retained.'
        print(cleanup_note)
        if report_cleanup is not None:
            report_cleanup(cleanup_note)
        print(f'Remaining pending reviews: {len(issues)}')
        return True

    print("\nFinalizing and verifying archives...")

    with terminal.compact_operation("Verifying archive backups", root=tag.script_folder):
        originals_zip = archive.update_original_downloads_archive()
        library_zip = archive.create_verified_zip(
            sort.music_library_folder, "MusicLibrary"
        )

    # Only mark complete after all archive and receipt checks pass
    record_completed_review(
        issue, receipt, originals_zip, library_zip
    )

    remaining = [
        entry for entry in issues
        if entry is not issue
    ]

    save_review_queue(remaining)
    issues[:] = remaining

    print(f"\nReview completed: {issue['album']}")
    print(f"Remaining pending reviews: {len(issues)}")
    with terminal.compact_operation("Verifying safe cleanup", root=tag.script_folder):
        quarantined = auto_quarantine_archived_completed(
            originals_zip, library_zip, allow_source_cleanup=allow_source_cleanup,
            import_name=issue["import_name"]
        )
        auto_purge_verified_quarantines(allow_source_cleanup=allow_source_cleanup)
    if quarantined:
        print(
            f"Verified imports quarantined: "
            f"{', '.join(quarantined)}"
        )
    else:
        print("Unfinished imports remain safely staged.")

    if report_cleanup is not None:
        errors = getattr(quarantined, 'errors', ())
        report_cleanup('Source cleanup needs attention. ' + str(errors[0]) if errors else _review_cleanup_note(issue, ()))
    return True


def _review_cleanup_note(issue, problems):
    staged = os.path.lexists(Path(tag.staging_folder) / issue['import_name'])
    if problems:
        if staged:
            return 'Shared source retained in Inbox or staging until its other tracks verify.'
        return 'Album cleared from staging. Shared download retained for the remaining tracks.'
    if staged:
        return 'Source cleanup pending. The staged folder is still present.'
    return 'Album cleared from staging and matching Inbox deliveries retired where present.'


def _choose_album_interpretation(issue, issues, *, focus=None):
    from reviewing.terminal import _choose_album_interpretation
    return _choose_album_interpretation(sys.modules[__name__], issue, issues, focus=focus)


def _retire_metadata_choices(issue):
    from reviewing.terminal import _retire_metadata_choices
    return _retire_metadata_choices(sys.modules[__name__], issue)


def _offline_album_review_rows(issue):
    from reviewing.terminal import _offline_album_review_rows
    return _offline_album_review_rows(sys.modules[__name__], issue)


def _show_album_review_worklist(issue, rows=None):
    from reviewing.terminal import _show_album_review_worklist
    return _show_album_review_worklist(sys.modules[__name__], issue, rows)


def _edit_offline_shared_metadata(issue, issues):
    from reviewing.terminal import _edit_offline_shared_metadata
    return _edit_offline_shared_metadata(sys.modules[__name__], issue, issues)


# Review albums sequentially, without returning to the list each time
@_serialized
def review_queue_menu(issues):
    from reviewing.terminal import review_queue_menu
    return review_queue_menu(sys.modules[__name__], issues)

# Find safe, previously approved decisions for an album
def reusable_review_decisions(key, album, pending_issues):
    staging = tag.staging_folder.resolve()

    tracks = tuple(sorted(
        Path(track["path"]).resolve()
        .relative_to(staging).as_posix()
        for track in album["tracks"]
    ))

    matches = [
        issue for issue in pending_issues
        if issue.get("import_name") == key[0]
        and tuple(sorted(issue.get("tracks", []))) == tracks
    ]

    # An ambiguous or missing queue entry cannot authorize changes
    if len(matches) != 1:
        return None, None, None

    issue = matches[0]
    metadata = _issue_decisions(issue) or None
    artwork = issue.get("artwork_decision")
    manual = issue.get("manual_fields")

    if metadata is None and artwork is None and not manual:
        return None, None, None

    # Older approvals without fingerprints require fresh review
    if issue.get("source_fingerprint") != review_fingerprint(issue):
        print(f"Saved approval needs fresh review: {album['album']}")
        return None, None, None

    if (
        metadata is not None
        and any(item.get("status") != "pending_application" for item in metadata)
    ):
        return None, None, None

    if (
        artwork is not None
        and artwork.get("status") != "pending_application"
    ):
        return None, None, None

    print(f"Reusing approved decisions: {album['album']}")
    return metadata, artwork, tag.validate_manual_metadata(manual)

@_serialized
def auto_quarantine_archived_completed(originals_zip, library_zip, *, allow_source_cleanup=False, import_name=None):
    from ingest.cleanup import auto_quarantine_archived_completed
    return auto_quarantine_archived_completed(sys.modules[__name__], originals_zip, library_zip,
        allow_source_cleanup=allow_source_cleanup, import_name=import_name)

def verify_archived_purge_candidates():
    from ingest.cleanup import verify_archived_purge_candidates
    return verify_archived_purge_candidates(sys.modules[__name__])

@_serialized
def purge_verified_archived_quarantine(approved=False):
    from ingest.cleanup import purge_verified_archived_quarantine
    return purge_verified_archived_quarantine(sys.modules[__name__], approved)

def verify_inbox_purge_candidates():
    from ingest.cleanup import verify_inbox_purge_candidates
    return verify_inbox_purge_candidates(sys.modules[__name__])

@_serialized
def purge_verified_inbox_quarantine(approved=False):
    from ingest.cleanup import purge_verified_inbox_quarantine
    return purge_verified_inbox_quarantine(sys.modules[__name__], approved)

def auto_purge_verified_quarantines(*, allow_source_cleanup=False):
    from ingest.cleanup import auto_purge_verified_quarantines
    return auto_purge_verified_quarantines(sys.modules[__name__],
        allow_source_cleanup=allow_source_cleanup)

def finish_prior_cleanup_before_ingest(*, allow_source_cleanup=False):
    from ingest.cleanup import finish_prior_cleanup_before_ingest
    return finish_prior_cleanup_before_ingest(sys.modules[__name__],
        allow_source_cleanup=allow_source_cleanup)


def get_acoustid_client_key():
    """Use an explicit session key, otherwise a protected persistent key."""
    key = os.environ.get("ACOUSTID_CLIENT_KEY", "").strip()
    if key:
        return key

    saved = Path.home() / ".config" / "mixie" / "acoustid_key"
    if saved.is_symlink():
        raise RuntimeError("Refusing symlinked AcoustID configuration.")
    if not saved.exists():
        return None
    if not saved.is_file():
        raise RuntimeError("AcoustID configuration is not a regular file.")
    if saved.stat().st_mode & 0o077:
        raise PermissionError("AcoustID key must have 0600 permissions.")
    return saved.read_text(encoding="utf-8").strip() or None


def review_manager_menu(issues):
    import reviewing.decisions as mixie_review_ui
    return mixie_review_ui.review_manager_menu(sys.modules[__name__], issues)


def _main(selection=None, *, allow_source_cleanup=False):
    import reviewing.session as sessions
    if selection == '1' and not sessions.fresh.get():
        with sessions.session(tag.script_folder):
            return _run_main(selection, allow_source_cleanup=allow_source_cleanup)
    return _run_main(selection, allow_source_cleanup=allow_source_cleanup)


def ingest_discoveries(batch):
    with ingest_session():
        saved = {}
        for issue in load_review_queue():
            saved.setdefault(issue['import_name'], []).append(issue)
        token = _sync_reviews.set(saved)
        try:
            return _run_main('1', discoveries=batch)
        finally:
            _sync_reviews.reset(token)


def _run_main(selection=None, *, allow_source_cleanup=False, discoveries=None):
    """Run a single ingest pass, from Inbox discovery to final backup and review."""
    from ingest.workflow import run
    return run(sys.modules[__name__], selection, allow_source_cleanup=allow_source_cleanup,
        discoveries=discoveries)

def _active_review_count():
    try:
        issues = load_review_queue()
        return sum(bool((Path(tag.staging_folder) / row.get('import_name', '')).is_dir())
                   and row.get('review_status') != 'reviewed'
                   and not _archive_pending(row) for row in issues)
    except (OSError, ValueError, TypeError, KeyError):
        return '?'


def _main_choice():
    terminal.header('Music Manager', 'Offline-first music ingestion')
    count = _active_review_count()
    if _import_first_enabled():
        print(f'1. Ingest Music\n2. Repair Library\n3. Sync Device\n4. Review Pending Albums ({count})\n5. Backup Music Library (album ZIPs)\n6. Settings & Personalization\n7. Diagnostics\n0. Exit')
        return input('\nSelect an option (0-7): ').strip()
    print(f'1. Ingest Music\n2. Repair Library\n3. Sync Device\n4. Review Pending Albums ({count})\n5. Settings & Personalization\n6. Diagnostics\n0. Exit')
    return input('\nSelect an option (0-6): ').strip()


def _run_diagnostics():
    import subprocess
    root = Path(tag.script_folder)
    terminal.header('Diagnostics', 'Tests use disposable isolated workspaces')
    print('1. Quick offline regression tests')
    print('2. Full offline regression tests')
    print('0. Return to Main Menu')
    option = input('Select an option: ').strip()
    if option not in ('1', '2'):
        return
    name = 'run_quick.py' if option == '1' else 'run_isolated.py'
    runner = root / 'tests' / name
    if runner.is_symlink() or not runner.is_file():
        print(f'Diagnostic runner missing or unsafe: {runner}')
        return
    result = subprocess.run([sys.executable, '-I', '-B', str(runner)], check=False, cwd=root)
    print(f'\nDiagnostics finished (exit code {result.returncode}).')
    print(f'Full output and logs are under {root / ".mixie_logs"}.')


def _backup_library():
    from backups import library, retention
    import mixie_config
    policy = mixie_config.load()['backup_retention']
    _prepare_artist_archives()
    retention.reconcile(library.backup_library(), policy)


def main():
    if sys.argv[1:2] == ['--compact-staging']:
        from ingest import compact
        with ingest_session():
            return compact.cli(sys.modules[__name__], sys.argv[2:])
    if sys.argv[1:2] == ['--cleanup-albums']:
        from ingest.finalize_staging import clean_shared_albums
        if sys.argv[2:] not in ([], ['--apply']):
            raise SystemExit('Use --cleanup-albums to preview or --cleanup-albums --apply to clean.')
        with ingest_session():
            return clean_shared_albums(sys.modules[__name__], apply=bool(sys.argv[2:]))
    if sys.argv[1:2] == ['--resolve-backups']:
        from backups.retention import resolve
        if len(sys.argv) != 4:
            raise SystemExit('Use --resolve-backups TOKEN restore|retain|remove')
        with ingest_session():
            return resolve(*sys.argv[2:])
    if sys.argv[1:2] == ['--migrate-backups']:
        from backups.migration import cli
        with ingest_session():
            return cli(sys.argv[2:])
    if sys.argv[1:2] == ['--retire-backups']:
        from backups.retirement import retire
        args = sys.argv[2:]
        if args and (len(args) != 2 or args[0] != '--discard-history' or not args[1]):
            raise SystemExit('Preview with --retire-backups first.')
        with ingest_session():
            return retire(args[1] if args else None)
    if sys.argv[1:] == ['--backup-library']:
        with ingest_session():
            return _backup_library()
    if sys.argv[1:2] == ['--sync-preview']:
        from sync.cli import dry_run
        return dry_run(sys.modules[__name__], sys.argv[2:])
    if sys.argv[1:] == ['--ingest-sync']:
        return ingest_discoveries(json.load(sys.stdin))
    if sys.argv[1:2] in (['--repair-archives'], ['--archive-status']):
        import mixie_archive_layout as layout
        args = sys.argv[2:]
        if sys.argv[1] == '--archive-status' and not args:
            print('Archive folder:', archive.backup_folder)
            print('Artist ZIP layout active:', bool(layout.active(archive.backup_folder)))
            _print_archive_layout(layout.visible_tree(archive.backup_folder))
            return
        if sys.argv[1] != '--repair-archives' or (args and (len(args) != 2 or args[0] != '--backup-copy')):
            raise SystemExit('Use --archive-status or --repair-archives [--backup-copy PATH].')
        try:
            with ingest_session(archive_maintenance=True):
                if not _import_first_enabled():
                    raise ValueError('Archive repair requires the verified-library-first installation.')
                report = _repair_artist_archives(Path(args[1]) if args else None)
                _print_archive_layout(report)
                print(f"Verified {report['zip_inventories_read']} ZIP inventories against archive receipts.")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, EOFError, zipfile.BadZipFile) as error:
            raise SystemExit('Archive repair incomplete: ' + str(error)) from None
        return
    if sys.argv[1:2] == ['--keep-library-purchase']:
        if len(sys.argv) != 6:
            raise ValueError('Use --keep-library-purchase ALBUM FILENAME PURCHASE_SHA256 LIBRARY_RELATIVE_PATH.')
        with ingest_session():
            return keep_pending_purchase(*sys.argv[2:])
    if sys.argv[1:2] == ['--confirm-cue-track']:
        if len(sys.argv) != 7:
            raise ValueError('Use --confirm-cue-track ALBUM FILENAME SHA256 HEARD_TITLE FINGERPRINT_TITLE.')
        with ingest_session():
            return confirm_pending_cue(*sys.argv[2:])
    if sys.argv[1:2] == ['--inspect-pending']:
        return inspect_pending_sources(sys.argv[2:])
    if sys.argv[1:] == ['--queue-status']:
        for row in load_review_queue():
            path = Path(tag.staging_folder) / row['import_name']
            state = ('archive pending' if _archive_pending(row) else
                     'approved, awaiting Apply' if row.get('review_status') == 'reviewed' else
                     'awaiting provider' if (row.get('details') or {}).get('kind') == 'provider_unavailable'
                     else 'needs review')
            print(f"{state} | {row.get('album','Unknown album')} | {len(row.get('tracks',()))} tracks | "
                  + ('staged' if path.is_dir() and not path.is_symlink() else 'source absent'))
        return
    arguments = [argument for argument in sys.argv[1:] if argument != '--allow-source-cleanup']
    allow_source_cleanup = '--allow-source-cleanup' in sys.argv[1:]
    auto = arguments == ['--auto-ingest']
    if arguments == ['--review-pending']:
        with ingest_session():
            return _main('4', allow_source_cleanup=False)
    if arguments and not auto:
        with ingest_session():
            return _main(None, allow_source_cleanup=allow_source_cleanup)
    # TTY sessions return to the menu after ingest/review. Piped or automated
    # invocations remain one-shot to preserve batch and scripted callers.
    interactive = not auto and sys.stdin.isatty()
    while True:
        selection = '1' if auto else _main_choice()
        import_first = _import_first_enabled()
        exit_choice = '0'
        settings_choice = '6' if import_first else '5'
        diagnostics_choice = '7' if import_first else '6'
        if selection == exit_choice:
            return
        if selection == settings_choice:
            import mixie_settings
            with ingest_session():
                must_restart = mixie_settings.settings_menu()
            if must_restart or not interactive:
                if must_restart:
                    print('Configuration saved. Restart MIXIE to activate the new storage directories.')
                return
            continue
        if selection == diagnostics_choice:
            _run_diagnostics()
            if not interactive:
                return
            continue
        locked_selections = (None, '1', '4', '5') if import_first else (None, '1', '4')
        try:
            if selection in locked_selections:
                with ingest_session():
                    _main(selection, allow_source_cleanup=allow_source_cleanup)
            else:
                _main(selection, allow_source_cleanup=allow_source_cleanup)
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Ingest/review stopped safely: {error}")
            if selection == '1':
                _ingest_report(errors=1)
        if not interactive:
            return


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as error:
        if sys.argv[1:2] in (['--cleanup-albums'], ['--compact-staging']):
            raise SystemExit(f'Album cleanup incomplete. {error}') from None
        if sys.argv[1:2] not in (['--backup-library'], ['--retire-backups'], ['--resolve-backups'], ['--migrate-backups']):
            raise
        raise SystemExit(f'Backup operation incomplete: {error}') from None
