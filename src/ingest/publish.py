"""Verify a complete working copy and, when requested, publish the tagged album."""
from mixie_partial_folders import live_path as live_library_path
from pathlib import Path
import archive
import audio
import constants
import mixie_artwork
import mixie_recording_tags as recording_tags
from mixie_versions import compilation_changes, compilation_credit
import mixie_terminal as terminal
import os
import re
import review
import sort
import tag


def _existing_front(assets, folder, working_folder, protected):
    """Protect an established library cover, including its spelling and receipt."""
    import mixie_finalizer
    from shutil import copyfile

    primary = assets[0]
    source = Path(primary['path'])
    target = sort._asset_spelling(folder / source.name)
    if not target.exists() and folder.is_dir():
        # A prior delivery might be PNG while the new one is JPEG, or vice versa.
        others = [p for p in folder.iterdir() if p.name.casefold() in ('cover.jpg', 'cover.png', 'cover.jpeg')]
        if len(others) == 1:
            target = sort._asset_spelling(others[0])
    if not target.is_file():
        return None
    before = sort.file_checksum(target)
    if before == sort.file_checksum(source) and target.suffix.lower() == source.suffix.lower():
        return None
    comparison = mixie_artwork.compare_front_files(source, target)
    if comparison is None:
        raise ValueError(f'Cannot verify the existing album cover: {target.name}')
    same_format = target.suffix.lower() == source.suffix.lower()
    if comparison == 'better' and same_format and not protected(target) and not mixie_finalizer.archived_library_path(target):
        return before
    if comparison == 'same' and same_format:
        return None
    if comparison != 'same':
        assets.append(dict(primary, relative_path='Original Artwork/' + source.name))
    # Pin the incumbent as the actual receipt cover. Keep a distinct or better
    # incoming image alongside it when the incumbent cannot be replaced.
    saved = Path(working_folder) / '.existing' / target.name
    saved.parent.mkdir()
    copyfile(target, saved)
    if sort.file_checksum(saved) != before:
        raise RuntimeError('Library cover changed during comparison.')
    primary.update(path=saved, relative_path=target.name)
    return None


def finish_disc_and_genre_tags(service, plan, album, targets, working_folder):
    """Finish the working copies. Return writes and tracks assigned Unknown."""
    writes = 0
    full_disc_count = (plan.get("release_totals") or {}).get("disc_total")
    if full_disc_count is None and plan.get("numbering_totals"):
        counts = {data.get("disc_total") for data in plan["numbering_totals"].values()}
        full_disc_count = next(iter(counts)) if len(counts) == 1 else None
    for target in targets:
        writes += tag.remove_uncertain_genre_on_copy(target, working_folder)
        if full_disc_count == 1:
            writes += tag.remove_single_disc_tags_on_copy(target, working_folder)
    genres = {}
    for target in targets:
        metadata = tag.read_track_metadata(target)
        genres[target] = metadata['genre']
        for field, value in compilation_changes(metadata).items():
            writes += tag.replace_reviewed_text_on_copy(target, working_folder, field, value)
            if tag.read_track_metadata(target)[field] != (value,):
                raise RuntimeError(f'Compilation credit verification failed on {target.name}.')
    # Fill a missing genre after removing placeholder values.
    present_genres = [value for row in genres.values() for value in row
                      if not tag.is_uncertain_genre(value)]
    source_genre = None
    if plan.get('provenance') == 'source_consistent':
        # Coherent album classification may fill individual missing tags.
        # A mixed-genre album retains all existing classifications.
        groups = {tag._normalize_label(value) for value in present_genres}
        if len(groups) == 1 and len(present_genres) >= 2:
            source_genre = present_genres[0]
        elif not present_genres:
            artist_for_genre = (plan.get('_batch_common') or {}).get('album_artist')
            if artist_for_genre and artist_for_genre != 'Various Artists':
                source_genre = service._catalog_genre_hint(album, artist_for_genre)
    unknown_genre_targets = set()
    for target, values in genres.items():
        if any(not tag.is_uncertain_genre(value) for value in values):
            continue
        if source_genre:
            writes += tag.replace_reviewed_text_on_copy(target, working_folder,
                                                       'genre', source_genre)
        else:
            writes += tag.set_unknown_genre_on_copy(target, working_folder)
            unknown_genre_targets.add(target)
    return writes, unknown_genre_targets


def prepare_or_publish(service, plan, album, commit=False, auto=False, *, same_batch_receipts=()):
    from shutil import copy2
    from tempfile import TemporaryDirectory
    from media.streams import open_audio as File
    from mutagen.mp3 import MP3
    from mutagen.wave import WAVE
    from mutagen.aiff import AIFF
    from mutagen.flac import FLAC

    if commit:
        service.finish_prior_cleanup_before_ingest()
    if plan.get("numbering_deferred"):
        raise ValueError("Reviewed numbering totals remain deferred; import is blocked.")
    originals = sorted({Path(path).resolve() for path in plan["matched"].values()})
    inventory = {Path(track["path"]).resolve() for track in album["tracks"]}
    if not originals or set(originals) != inventory or len(originals) != len(plan["matched"]):
        raise ValueError("Every source must be mapped exactly once; subset imports are forbidden.")
    source_issue = service._album_issue(album)
    source_manifest = service.completion_source_manifest(source_issue)
    current_fingerprint = service.completion_fingerprint(source_issue["import_name"], service._source_rows(source_issue, source_manifest), source_manifest)
    if plan.get("source_fingerprint", current_fingerprint) != current_fingerprint:
        raise ValueError("Source changed since preview or approval.")
    interpretation = plan.get("interpretation")
    choice = None
    if interpretation is not None:
        if (not isinstance(interpretation, dict) or interpretation.get("status") != "pending_application"
                or interpretation.get("user_approved") is not True
                or interpretation.get("independently_verified") is not False
                or interpretation.get("source_fingerprint") != current_fingerprint
                or plan.get("provenance") != "user_approved"):
            raise ValueError("Interpretation approval is stale or falsely labelled as independent verification.")
        if interpretation.get("release_id") is None and not plan.get("partial"):
            raise ValueError("An offline interpretation cannot claim complete commercial release coverage.")
        if any(identity.get("verified") is not False or identity.get("user_approved") is not True
               for identity in plan.get("identities", {}).values()):
            raise ValueError("Approved interpretation identities must remain user-approved, not verified.")
    for decision in service._decision_list(plan.get("reviewed_decision")):
        if decision.get("source_fingerprint", current_fingerprint) != current_fingerprint:
            raise ValueError("Saved metadata/numbering source approval changed.")
    if plan.get("partial") and plan.get("provenance") not in ("independently_verified_partial", "source_consistent") and not (
            isinstance(plan.get("interpretation"), dict)
            and plan["interpretation"].get("status") == "pending_application"
            and plan["interpretation"].get("user_approved") is True):
        raise ValueError("Partial release imports require verified evidence or explicit interpretation.")
    if plan.get("provenance") == "independently_verified_partial":
        if (plan.get("interpretation") is not None or not plan.get("partial")
                or len(plan.get("matched", {})) != len(originals)
                or not plan.get("compatible_ids")
                or not plan.get("release_tracks")
                or len(plan["release_tracks"]) <= len(originals)):
            raise ValueError("Invalid independent partial album evidence.")
    identities = plan.get("identities", {})
    for change in plan.get("proposals", ()):
        if not isinstance(change, dict) or change.get("verified_release_position") is not True:
            continue
        # The official single uses a complete catalog tracklist. Its immutable
        # source plan, including every proposed value, is rebuilt below.
        if (plan.get('provenance') == 'source_consistent' and auto and source_manifest.get('provenance')
                and any((plan.get('source_confidence') or {}).get(k) for k in ('single_release_id', 'parent_release_id'))):
            continue
        if (not auto or plan.get("provenance") not in
                ("independently_verified", "independently_verified_partial")
                or interpretation is not None or not plan.get("compatible_ids")
                or not plan.get("release_tracks")
                or len(plan.get("matched", {})) != len(originals)):
            raise ValueError("Automatic numbering replacement lacks independently verified album evidence.")
        owner = Path(change.get("path", "")).resolve()
        position = next((pos for pos, source in plan["matched"].items()
                         if Path(source).resolve() == owner), None)
        field = change.get("field")
        if position and field == "track_total":
            expected = str(sum(int(row["disc"]) == int(position[0])
                               for row in plan["release_tracks"]))
        elif position and field == "disc_total":
            expected = str(len({int(row["disc"]) for row in plan["release_tracks"]}))
        else:
            expected = (str(position[0]) if field == "disc_number" else
                        str(position[1]) if field == "track_number" else None) if position else None
        if owner not in originals or not isinstance(identities.get(str(owner)), dict) or identities[str(owner)].get("verified") is not True:
            raise ValueError("Automatic numbering replacement has no verified recording identity.")
        if expected is not None and str(change.get("value")) != expected:
            raise ValueError("Automatic numbering replacement contradicts verified release position.")
    if source_manifest["provenance"] is not None:
        required = {"identities", "source_fingerprint", "source_manifest", "audits",
                    "evaluations", "release_tracks", "compatible_ids"}
        if not required <= plan.keys() or plan["source_manifest"] != source_manifest:
            raise ValueError("Managed commits require the complete, snapshot-bound identification plan.")
        if ((plan.get("provenance") != "source_consistent"
             and set(identities) != {str(path) for path in originals})
                or {Path(row["path"]).resolve() for row in plan["audits"]} != inventory
                or not plan["release_tracks"]):
            raise ValueError("Managed commit identity evidence is incomplete.")
        if plan.get("provenance") == "source_consistent":
            # This is preservation of supplied tags and art, not proof of a
            # catalog recording ID. Never accept fabricated release identities.
            if (not auto or interpretation is not None or identities or plan['compatible_ids']
                    or plan['evaluations'] or plan.get('auto_album_fields') or plan.get('album_overrides')
                    or plan.get('reviewed_decision') or plan.get('artwork_decision') or plan.get('manual_fields')
                    or plan.get('numbering_totals') or any((plan.get('tag_edits') or {}).values())
                    ):
                raise ValueError("Source-consistent album claimed unsupported catalog evidence.")
            import mixie_source_librarian
            import reviewing.questions as questions
            choice = questions.selected_cover(current_fingerprint)
            rechecked = mixie_source_librarian.propose_source_album(
                album, plan['audits'], source_manifest, current_fingerprint,
                service.album_asset_root(album),
                **({'selected_cover':service._review_artwork_snapshot(choice)} if choice else {}),
                allow_preliminary=plan.get('_source_after_catalog') is True,
                **({'match_recordings':True} if plan['source_confidence'].get('recording_sequence') else {}),
                edition_ids=plan.get('_label_edition_ids', ()),
                search_singles=lambda artist, title: service._nominate_named_album_releases(title, artist, plan['audits']))
            if rechecked is None or any(rechecked[field] != plan.get(field) for field in (
                    'matched', 'partial', 'release_totals', 'release_tracks', 'proposals', 'artwork',
                    '_batch_common', 'source_confidence')):
                raise ValueError("Source-consistent album evidence changed since preview.")
        elif interpretation is None and (not plan["evaluations"] or not plan["compatible_ids"]
                or plan.get("provenance") not in ("independently_verified", "independently_verified_partial")):
            raise ValueError("Managed automatic commits require corroborated release evidence.")
        for identity in identities.values():
            tag.validate_recording_identity(identity)
    if auto and source_manifest.get('provenance') and not interpretation:
        import reviewing.questions as questions
        if questions.held_track(current_fingerprint):
            raise ValueError('This delivery has an outstanding listening decision.')
        choice = questions.selected_cover(current_fingerprint)
        if choice and service._review_artwork_snapshot(choice) != plan['artwork']:
            raise ValueError('The selected cover changed after the preview.')
    label_changes = [p for p in plan.get('proposals', ()) if p.get('source') == recording_tags.SOURCE]
    filing_changes = [p for p in plan.get('proposals', ()) if p.get('source') == 'official_single_filing']
    source_text = [p for p in plan.get('proposals', ()) if p.get('source') == 'source_album_labels']
    cue_numbering = any(p.get('source') == 'complete_source_cue' or p.get('cue_position') for p in plan.get('proposals', ()))
    edition_numbers = any(p.get('source') == 'complete_named_edition' or p.get('edition_position')
                          for p in plan.get('proposals', ()))
    if edition_numbers and not (plan.get('source_confidence') or {}).get('printed_title_editions'):
        raise ValueError('Edition numbering requires confirmed, printed track credits.')
    local_counts = any(p.get('local_track_total') or p.get('source')=='complete_local_sequence' for p in plan.get('proposals', ()))
    if (source_text or cue_numbering or edition_numbers or local_counts) and not (auto and source_manifest.get('provenance')
            and plan.get('provenance') == 'source_consistent'):
        raise ValueError('Source label or cue corrections require a rechecked managed delivery.')
    if filing_changes and not (auto and source_manifest.get('provenance') and plan.get('provenance') == 'source_consistent'
                               and (plan.get('source_confidence') or {}).get('single_release_id')):
        raise ValueError("An official Single filing needs a verified source-bound plan.")
    if label_changes:
        if not auto or interpretation is not None or not source_manifest.get('provenance'):
            raise ValueError("Recording tag replacements require an independently checked automatic plan.")
        if plan.get('provenance') != 'source_consistent':
            audit_by_path = {Path(row['path']).resolve(): row for row in plan['audits']}
            checked = []
            for track in album['tracks']:
                path = Path(track['path']).resolve()
                checked.extend(recording_tags.track_corrections(track, audit_by_path[path], identities.get(str(path))))
            if (checked != label_changes or plan.get('reviewed_decision')
                    or any((plan.get('tag_edits') or {}).values())):
                raise ValueError("Recording tag evidence changed since preview.")
    if identities and set(identities) != {str(path) for path in originals}:
        raise ValueError("Identity evidence does not cover every source exactly once.")
    staging_root = tag.staging_folder.resolve()
    for source in originals:
        if not source.is_relative_to(staging_root):
            raise PermissionError("Source is outside staging.")
    # Review edits occur on disposable working files. Keep the actual inputs
    # in place until the finished library ZIP and source ownership both verify.
    if commit and (plan.get('provenance') == 'user_approved'
                   or any(a.get('status') == 'invalid_audio' for a in plan.get('audits') or ())):
        for path in originals:
            valid, reason = audio.validate_audio(path)
            if not valid:
                raise ValueError(f'Audio verification failed for {path.name}. Staged files retained. {reason}')
    original_hashes = {path: sort.file_checksum(path) for path in originals}
    import_root = staging_root / source_issue["import_name"]
    if any(digest.hex() != source_manifest["payload_hashes"].get(path.relative_to(import_root).as_posix())
           for path, digest in original_hashes.items()):
        raise RuntimeError("Staged source changed before copying.")


    receipt = None
    with TemporaryDirectory(
        prefix=".mixie-work-",
        dir=tag.script_folder.parent
    ) as working_folder:
        copies = {}
        for index, source in enumerate(originals):
            target = Path(working_folder) / f"{index:03d}-{source.name}"
            copy2(source, target)
            if target.is_symlink() or sort.file_checksum(target) != original_hashes[source]:
                raise RuntimeError("Initial working copy differs from the approved source bytes.")
            copies[source] = target

        # Display explicit phases; source files remain unchanged.
        terminal.pass_status(4, "Apply and verify working copies")
        # Redirect every metadata correction to its working copy
        corrections = [
            {
                **proposal,
                "path": copies[Path(proposal["path"]).resolve()]
            }
            for proposal in plan["proposals"] if proposal.get("source") not in (recording_tags.SOURCE, "official_single_filing", "source_album_labels")
        ]
        writes = tag.apply_corrections(
            corrections, approved=True
        )

        labels_by_source = {}
        for change in label_changes + filing_changes + source_text:
            source, field = change['path'], change['field']
            metadata = tag.read_track_metadata(copies[source])
            previous = (change['previous'],) if change['source'] == recording_tags.SOURCE else change['previous']
            if metadata is None or metadata[field] != previous:
                raise ValueError('Recording tag on working copy differs from the reviewed source.')
            writes += tag.replace_reviewed_text_on_copy(copies[source], working_folder, field, change['value'])
            labels_by_source.setdefault(source, {})[field] = change['value']

        # Automatic album metadata is authorized only by a complete,
        # independently corroborated source-to-release mapping.
        fields=plan.get('auto_album_fields') or {}
        if fields:
            if (plan.get('provenance') not in ('independently_verified','independently_verified_partial')
                    or plan.get('interpretation') is not None or not plan.get('compatible_ids')
                    or set(fields)-{'album','album_artist','date','genre'}):
                raise ValueError('Album metadata has no independent verification authority.')
            for target in copies.values():
                for field,value in fields.items():
                    writes += tag.replace_reviewed_text_on_copy(target,working_folder,field,value)
                    saved=tag.read_track_metadata(target)
                    if saved is None or saved[field]!=(value,):
                        raise RuntimeError('Working-copy album metadata verification failed.')

        # Recording titles must actually reach the independent copies, not just logs.
        for source, target in copies.items():
            if str(source) in identities:
                try:
                    # Only a complete independently verified release mapping
                    # can replace a conflicting source Artist automatically.
                    # The copy is disposable until every output check passes.
                    verified_full_release = (
                        auto and plan.get('provenance') == 'independently_verified'
                        and not plan.get('partial') and plan.get('interpretation') is None
                        and plan.get('compatible_ids')
                        and len(plan.get('matched', {})) == len(originals)
                        and len(plan.get('release_tracks', [])) == len(originals)
                        and identities[str(source)].get('verified') is True
                        and not identities[str(source)].get('user_approved'))
                    writes += tag.apply_verified_identity_on_copy(
                        target, working_folder, identities[str(source)],
                        authoritative_release=bool(verified_full_release))
                except tag.MetadataConflictError as error:
                    raise tag.MetadataConflictError(error.field, source, error.existing, error.expected) from error
                saved = tag.read_track_metadata(target)
                identity = tag.validate_recording_identity(identities[str(source)])
                if saved is None or any(len(saved[field]) != 1 or
                        tag._normalize_label(saved[field][0]) != tag._normalize_label(identity[field])
                        for field in ("title", "artist")):
                    raise RuntimeError("Working-copy recording identity verification failed.")
        effective = service._effective_text_decisions(plan.get("reviewed_decision"), originals)
        for (source, field), decision in effective.items():
            target, value = copies[source], decision["value"]
            writes += tag.replace_reviewed_text_on_copy(target, working_folder, field, value)
            saved = tag.read_track_metadata(target)
            if saved is None or saved[field] != (value,):
                raise RuntimeError(f"Reviewed metadata mismatch: {target.name}")
        for field, value in plan.get("album_overrides", {}).items():
            if field not in ("album", "album_artist") or plan.get("provenance") != "user_approved":
                raise ValueError("Album overrides require explicit interpretation approval.")
            for target in copies.values():
                writes += tag.replace_reviewed_text_on_copy(target, working_folder, field, value)
                saved = tag.read_track_metadata(target)
                if saved is None or saved[field] != (value,):
                    raise RuntimeError("Reviewed album override verification failed.")


        # Explicit tag choices are applied last on independent working copies.
        # They cannot create or verify a recording/release mapping on their own.
        edited = service._validated_tag_edits(plan.get("tag_edits"), originals)
        for source, target in copies.items():
            fields = dict(edited["album"])
            fields.update(edited["tracks"].get(str(source), {}))
            for field in ("album", "album_artist", "artist", "title"):
                if field not in fields:
                    continue
                selected = fields[field]
                writes += tag.replace_reviewed_text_on_copy(target, working_folder, field, selected)
                saved = tag.read_track_metadata(target)
                if saved is None or saved[field] != (selected,):
                    raise RuntimeError(f"Human tag edit was not verified: {target.name} / {field}")

        # Apply explicitly reviewed date/genre choices ONLY to working
        # copies. They may legitimately replace conflicting source tags.
        for field, value in tag.validate_manual_metadata(plan.get("manual_fields")).items():
            for source, target in copies.items():
                if any(item["field"] == field and (item.get("path") is None or Path(item["path"]).resolve() == source)
                       for item in service._decision_list(plan.get("reviewed_decision"))):
                    continue  # A path-scoped saved choice is not lost to an album-wide fallback.
                writes += tag.replace_reviewed_text_on_copy(target, working_folder, field, value)
                saved = tag.read_track_metadata(target)
                if saved is None or saved[field] != (value,):
                    raise RuntimeError("Manual metadata verification failed.")

        # A library retest supplies its own folder cover alongside any saved
        # originals. Decide once which bytes to publish and which to file as extras.
        album_source = service.album_asset_root(album, matched=plan["matched"])
        if album_source is None:
            if any(Path(path).suffix.lower() not in constants.music_file_types
                   for path in source_manifest.get('payload_hashes', {})):
                service.print("Shared import extras require album assignment.")
            supplied_assets = []
        else:
            supplied_assets = sort.scan_import_assets(album_source)
        artwork = plan["artwork"]
        managed = (auto and bool(source_manifest.get('provenance')) and interpretation is None
                   and plan.get('provenance') in ('independently_verified_partial','independently_verified','source_consistent'))
        if managed:
            artwork, supplied_assets = mixie_artwork.consolidate_fronts(
                artwork, supplied_assets, locked=bool(choice or plan.get('artwork_decision')))

        filled = []
        for source, target in copies.items():
            if tag.preserve_or_fill_cover(source, target, working_folder, artwork):
                filled.append(source.name)
        terminal.album_stage(f"Embedded covers kept on {len(copies)-len(filled)} tracks, filled on {len(filled)}, missing 0.")
        for name in filled:
            terminal.album_stage(f"Filled missing cover: {name}")

        changes, unknown_genre_targets = finish_disc_and_genre_tags(
            service, plan, album, copies.values(), working_folder
        )
        writes += changes
        for source, expected in labels_by_source.items():
            for field in ('artist', 'album_artist'):
                if field in expected:
                    expected[field] = compilation_credit(expected[field])
            service._verify_recording_tags(copies[source], expected)
        plan['_verified_changes'] = terminal.show_verified_changes(
            album['tracks'], copies, tag_service=tag)

        if plan.get("provenance") == "source_consistent":
            import mixie_library_merge
            for source, target in copies.items():
                if not mixie_library_merge.identical_encoded_audio(source, target):
                    raise RuntimeError(f"Audio stream changed during metadata writing: {source.name}")

        # Prepare library sorting from verified working copies
        service.print("\nPlanning library destinations...")
        positions = {
            Path(path).resolve(): (str(disc), str(number))
            for (disc, number), path in plan["matched"].items()
        }
        full_totals = plan.get("release_totals")
        if full_totals is None and plan.get("release_tracks") and plan.get("provenance") != "user_approved":
            full_totals = service._release_totals(plan["release_tracks"])
        if full_totals is None and not plan.get("partial") and interpretation is None:
            full_totals = service._release_totals([{"disc": disc, "number": number} for disc, number in plan["matched"]])
        approved_totals = plan.get("numbering_totals", {})
        verified_tracks = []
        for source, target in copies.items():
            metadata = tag.read_track_metadata(target)
            if metadata is None:
                raise ValueError(f"Cannot read tags: {target.name}")
            def required(field, metadata=metadata, target=target):
                values = metadata[field]
                if len(values) != 1 or not values[0].strip():
                    raise ValueError(
                        f"Missing or ambiguous {field}: {target.name}"
                    )
                return values[0].strip()
            disc, number = positions[source]
            actual_number, _ = tag.parse_track_number(
                metadata["track_number"]
            )
            unknown_position = (plan.get("provenance") == "source_consistent" and plan.get("partial")
                                and int(number) == 0 and not metadata["track_number"])
            if not unknown_position and (actual_number is None or int(actual_number) != int(number)):
                raise ValueError(
                    f"Track number verification failed: {target.name}"
                )
            existing_disc, _ = tag.parse_disc_number(
                metadata["disc_number"]
            )
            if disc_count_for_track := (full_totals or {}).get("disc_total", approved_totals.get(str(source), {}).get("disc_total")):
                if disc_count_for_track == 1:
                    if metadata["disc_number"] or metadata["disc_total"] or tag.get_disc_totals(metadata):
                        raise ValueError(f"Single-disc tag cleanup failed: {target.name}")
                elif existing_disc != int(disc):
                    raise ValueError(f"Disc number verification failed: {target.name}")
            else:
                raise ValueError("Full-release or explicitly reviewed disc total is required.")
            explicit = approved_totals.get(str(source), {})
            disc_count = (full_totals or {}).get("disc_total", explicit.get("disc_total"))
            if not isinstance(disc_count, int) or disc_count < int(disc):
                raise ValueError("Full-release or explicit reviewed disc total is unavailable.")
            if disc_count > 1 and tag.get_disc_totals(metadata) != {disc_count}:
                raise ValueError(f"Disc total verification failed: {target.name}")
            if not (plan.get("provenance") in ("independently_verified_partial", "source_consistent") and not metadata["date"]):
                required("date")
            if any(tag.is_uncertain_genre(value) for value in metadata['genre']):
                # An intentionally written, read-back-verified final Unknown
                # label is permitted. Uncleaned source placeholders are not.
                if not (target in unknown_genre_targets and metadata['genre'] == ('Unknown',)):
                    raise ValueError(f'Uncertain genre placeholder survived output cleanup: {target.name}')
            disc_size = (full_totals or {}).get("track_totals", {}).get(str(disc), explicit.get("track_total"))
            unknown_total = (plan.get("provenance") == "source_consistent" and plan.get("partial")
                             and disc_size is None and not tag.get_track_totals(metadata))
            if not unknown_total and (not isinstance(disc_size, int) or disc_size < int(number)):
                raise ValueError("Full-release or explicit reviewed track total is unavailable.")
            totals = tag.get_track_totals(metadata)
            if not unknown_total and totals != {disc_size}:
                raise ValueError(f"Track total verification failed: {target.name}")
            terminal.mixie_events.emit('verify_progress', index=len(verified_tracks)+1, total=len(copies), filename=source.name)
            verified_tracks.append({
                "path": target,
                "artist": " & ".join(metadata["artist"]),
                "album_artist": required("album_artist"),
                "album": required("album"),
                "title": required("title"),
                "track_number": None if unknown_position else required("track_number"),
                "unknown_position": unknown_position,
                "disc_number": (
                    f"{disc}/{disc_count}" if disc_count > 1 else None
                )
            })

        # Preserve the validated artwork as a separate album cover
        if artwork["mime"] == "image/jpeg":
            cover_name = "cover.jpg"
        elif artwork["mime"] == "image/png":
            cover_name = "cover.png"
        else:
            raise ValueError("Unsupported album artwork format.")

        cover_path = Path(working_folder) / cover_name
        cover_path.write_bytes(artwork["data"])

        # Verify the temporary cover matches the selected image
        if cover_path.read_bytes() != artwork["data"]:
            raise RuntimeError("Artwork copy verification failed.")

        verified_assets = [{
            "path": cover_path,
            "relative_path": cover_name,
            "album_artist": verified_tracks[0]["album_artist"],
            "album": verified_tracks[0]["album"]
        }]

        # Preserve supplied booklet scans and other album artwork
        for asset in supplied_assets:
            source_asset = Path(asset["path"])
            relative = Path(asset["relative_path"])

            library_relative = relative

            if len(relative.parts) == 1 and (
                    relative.name.casefold() == cover_name.casefold()
                    or managed and relative.stem.casefold() in ('cover', 'front', 'folder')):
                library_relative = Path("Original Artwork") / relative

            # Other file types remain with the source until cleanup
            if source_asset.suffix.lower() not in (
                ".jpg", ".jpeg", ".png", ".pdf"
            ):
                continue

            target_asset = (
                Path(working_folder) / ".mixie-assets" / relative
            )
            target_asset.parent.mkdir(parents=True, exist_ok=True)
            copy2(source_asset, target_asset)

            if archive.file_hash(source_asset) != archive.file_hash(
                target_asset
            ):
                raise RuntimeError(
                    f"Extra asset verification failed: {relative}"
                )

            verified_assets.append({
                "path": target_asset,
                "relative_path": library_relative.as_posix(),
                "album_artist": verified_tracks[0]["album_artist"],
                "album": verified_tracks[0]["album"]
            })

        from ingest import artist_folders
        from mixie_versions import credit_key
        label_artist = verified_tracks[0]['album_artist']
        single_credit = (verified_tracks[0]['artist'] if len(verified_tracks) == 1 and not plan.get('partial')
                         and verified_tracks[0]['album'].casefold().endswith(' (single)') else None)
        identity = plan.get('folder_identity')
        if identity:
            owner = artist_folders.filing_credit(sort.music_library_folder, label_artist, single_credit=single_credit)
            if (credit_key(label_artist) not in {credit_key(identity['name']), credit_key(identity['credit'])}
                    or credit_key(owner) != credit_key(sort.safe_path_part(label_artist))):
                identity = None
        parent = artist_folders.choose(sort.music_library_folder, label_artist,
            identity=identity, entries=service._verified_imports().values() if identity else (),
            manifest=source_manifest, album=verified_tracks[0]['album'], single_credit=single_credit)
        for row in verified_tracks + verified_assets:
            row['folder_artist'] = parent.name
        if parent.name != sort.safe_path_part(label_artist):
            service.print(f'Using artist folder {parent.name} for {label_artist}.')
        base_label = sort.filing_directory(parent,verified_tracks[0]["album"]).name
        import ingest.ownership as ownership
        edition = ownership.edition_info(plan,album) if auto else None
        if edition:
            routed = (ownership.edition_folder(service,parent,base_label,edition)
                      if not plan.get("partial") or plan.get("interpretation") else base_label)
            if routed != base_label:
                for row in verified_tracks + verified_assets:
                    row['folder_album']=routed
                base_label=routed
            if (commit and service._import_first_enabled() and not plan.get('partial')
                    and not plan.get('interpretation') and len(verified_assets) == 1 and artwork == plan['artwork']):
                exact=ownership.full_copy_receipt(service,album,parent/base_label,edition,copies,plan)
                if exact is not None:
                    if identity:
                        exact.evidence['folder_identity'] = identity
                    service.print('Confirmed duplicate edition. Existing album and incoming files verified.')
                    return exact
        partial_name = re.compile(re.escape(base_label) + r" \(Incomplete, [0-9]+ of (?:[0-9]+|unknown)\)", re.I)
        prior_partials = {p for p in parent.iterdir() if partial_name.fullmatch(p.name)} if parent.is_dir() else set()
        existing_partial = None
        total = (full_totals or {}).get('album_total')
        canonical = parent / base_label
        catalog_purchase = (managed and plan.get('provenance') == 'independently_verified_partial'
                            and len(originals) == 1 and bool(plan.get('compatible_ids')))
        purchase = catalog_purchase
        purchase_folder, purchase_before, purchase_reuse, purchase_repairs = None, {}, {}, {}
        purchase_comparisons = {}
        move_to = None
        label = base_label
        if plan.get('partial') and managed:
            if total is not None and (type(total) is not int or len(verified_tracks) >= total):
                raise ValueError("Partial album completion evidence is invalid.")
            label = f"{verified_tracks[0]['album']} (Incomplete, {len(verified_tracks)} of {total or 'unknown'})"
        if len(prior_partials) > 1 or prior_partials and os.path.lexists(canonical):
            raise ValueError('The library contains multiple possible parent folders for this purchase.')
        if managed and (prior_partials or canonical.is_dir()):
            candidate = next(iter(prior_partials), canonical)
            sort._safe_directory(candidate)
            snapshot = sort.file_manifest(candidate)
            owned = [candidate/n for n in snapshot if Path(n).suffix.casefold() in constants.music_file_types]
            # A source-only extension needs an established parent count. A whole
            # delivery can also finish a previously receipted, incomplete parent.
            growing = bool(type(total) is int and owned and len(owned) < total)
            pins = service._receipt_protected_destinations(same_batch_receipts) if growing else {}
            has_history = bool(growing and all(pins.get(str(p)) == {snapshot[p.relative_to(candidate).as_posix()]}
                                               for p in owned))
            import mixie_partial_folders
            recovering = (not has_history and
                          mixie_partial_folders.recovery_matches(candidate, snapshot, current_fingerprint))
            # An existing incomplete folder can receive the same occupied slot without a
            # directory move. The purchase reconciler checks credits, parent totals and
            # decoded audio before reusing anything. Other slots still require ownership.
            same_partial_slots = False
            if (candidate in prior_partials and plan.get('partial') and not has_history and owned
                    and candidate == parent/sort.safe_path_part(label) and len(owned)==len(verified_tracks)):
                from mixie_album_purchase import _position
                existing = [tag.read_track_metadata(path) for path in owned]
                if all(existing):
                    slots = {_position(row) for row in existing}
                    same_partial_slots = len(slots)==len(owned) and slots=={
                        (int(d),int(n)) for d,n in plan['matched']}
            purchase = catalog_purchase or has_history or recovering or same_partial_slots
            if purchase:
                purchase_folder, purchase_before = candidate, snapshot
                label = candidate.name
                if candidate in prior_partials and growing and not recovering and not same_partial_slots:
                    if not has_history:
                        raise ValueError('A matching prior import receipt is required to move this partial album.')
                    move_to = canonical
            elif prior_partials and (not plan.get('partial') or candidate != parent/sort.safe_path_part(label)):
                raise ValueError('Existing partial album needs a verified parent sequence and matching receipt.')
            elif plan.get('partial'):
                if candidate == canonical:
                    raise ValueError('Existing album needs a receipt-safe partial merge; leave it for review.')
                existing_partial = candidate
        elif purchase:
            purchase_folder = canonical
            label = canonical.name
        elif prior_partials:
            raise ValueError('A prior partial edition needs a receipt-safe merge before publishing the full album.')
        if managed and (plan.get('partial') or purchase):
            for row in verified_tracks + verified_assets:
                row['folder_album'] = label
        upgrade_from = None
        if managed and not purchase:
            folder = sort.filing_directory(parent, label)
            upgrade_from = _existing_front(
                verified_assets, folder, working_folder,
                lambda p: str(p) in service._receipt_protected_destinations(same_batch_receipts))
        artwork_plan = sort.plan_album_assets(
            verified_assets, working_folder
        )

        # The planner may safely collapse identical artwork files
        # that resolve to the same library destination.
        if not artwork_plan or len(artwork_plan) > len(verified_assets):
            raise RuntimeError("Album artwork planning failed.")
        if upgrade_from:
            artwork_plan[0]['cover_upgrade_from'] = upgrade_from

        sorting_plan = sort.plan_library_sort(
            verified_tracks,
            approved=True,
            source_root=working_folder,
            check_existing=False
        )

        if len(sorting_plan) != len(verified_tracks):
            raise RuntimeError("Library sorting plan is incomplete.")
        if purchase and purchase_before:
            import mixie_album_purchase
            import mixie_finalizer
            def repair_protected(path):
                return (str(path) in service._receipt_protected_destinations(same_batch_receipts)
                        or mixie_finalizer.archived_library_path(path))
            purchase_reuse, purchase_repairs = mixie_album_purchase.reconcile(
                purchase_folder, purchase_before, sorting_plan, artwork_plan, plan['release_tracks'],
                plan['artwork'], service.artwork_difference, protected=repair_protected, parent_totals=full_totals,
                source_sequence=plan.get('provenance') == 'source_consistent',
                comparisons=purchase_comparisons, purchase_input=(originals[0], original_hashes[originals[0]].hex())
                if purchase and len(originals) == 1 else None)
            for path, repair in purchase_repairs.items():
                values = repair['written_tags']
                fields = [f"{field} = {values[field]}" if field in values else field for field in repair['fields']]
                terminal.album_stage(f"{Path(path).name}: {mixie_album_purchase.describe_comparison(purchase_comparisons[path])}, verified library repair of {', '.join(fields)}")
            for path in purchase_reuse:
                comparison = purchase_comparisons[path]
                text = mixie_album_purchase.describe_comparison(comparison)
                if comparison['kind'] != 'owner_kept_library':
                    text += '. Using the existing library copy with matching credits and cover'
                terminal.album_stage(f"{Path(path).name}: {text}.")
            if any(item['kind'] == 'owner_kept_library' for item in purchase_comparisons.values()):
                # The purchase has been matched against the existing library recording.
                # The owned album (including its existing artwork and extras) stays byte-identical.
                artwork_plan = [asset for asset in artwork_plan
                                if Path(asset['destination']).parent == purchase_folder
                                and Path(asset['destination']).name in purchase_before
                                and Path(asset['destination']).stem.casefold() in ('cover','front','folder')]
                if not artwork_plan:
                    raise ValueError('Keeping the existing album requires a verified existing front-cover file for its archive receipt.')
        if managed and not purchase and any(Path(item['destination']).is_file() for item in sorting_plan):
            import mixie_library_merge
            import mixie_finalizer
            pins = service._receipt_protected_destinations(same_batch_receipts)
            def bound(path):
                return str(path) in pins or mixie_finalizer.archived_library_path(path)
            for item in sorting_plan:
                dest = Path(item['destination'])
                repair = mixie_library_merge.prepare_existing_cover_merge(
                    Path(item['source']), dest, working_folder, protected=bound)
                if repair:
                    purchase_repairs[str(dest)] = repair
                    terminal.album_stage(f"{dest.name}: existing library pictures retained, verified corrections to {', '.join(repair['fields'])}.")
        from mixie_album_purchase import same_recording_bytes as reviewed_same_audio
        reviewed_merge = auto and plan.get('provenance') == 'user_approved' and bool(interpretation)
        if (managed or reviewed_merge) and not purchase and not commit:
            import mixie_library_merge
            try:
                projected = mixie_library_merge.commit_verified_audio_plan(sorting_plan + artwork_plan,
                    (item['destination'] for item in sorting_plan), protected=service._receipt_protected_destinations(same_batch_receipts),
                    allow_stale_receipt_reuse=service._import_first_enabled(), purchase_repairs=purchase_repairs,
                    preview=True, reviewed_audio=reviewed_merge)
                if reviewed_merge:
                    notes = []
                    for item in sorting_plan:
                        if str(item['destination']) not in projected.reused_stream:
                            continue
                        incoming = tag.read_track_metadata(item['source'])
                        existing = tag.read_track_metadata(item['destination'])
                        fields = [k for k in ('title','artist','album','album_artist','date','genre','track_number',
                                  'track_total','disc_number','disc_total') if incoming[k] != existing[k]]
                        if fields:
                            notes.append(Path(item['destination']).name + ' (' + ', '.join(fields) + ')')
                    plan['_review_keeps_library_tags'] = notes
            except mixie_library_merge.LibraryAudioConflict as error:
                originals_by_copy = {str(copy):str(source) for source,copy in copies.items()}
                error.incoming = originals_by_copy.get(error.incoming, error.incoming)
                raise
        if purchase and total:
            from mixie_album_purchase import _position
            occupied = {_position(tag.read_track_metadata(purchase_folder/n)) for n in purchase_before
                        if Path(n).suffix.casefold() in constants.music_file_types}
            occupied.update(_position(tag.read_track_metadata(Path(item['source']))) for item in sorting_plan)
            terminal.album_stage(f"Album coverage after this delivery: {len(occupied)} of {total} tracks.")
            if move_to and len(occupied) < total:
                next_label = f"{base_label} (Incomplete, {len(occupied)} of {total})"
                next_folder = parent / next_label
                move_to = None if next_folder == purchase_folder else next_folder
            if move_to:
                terminal.album_stage(f"Verified album folder move on import: {purchase_folder.name} → {move_to.name}")
        if existing_partial is not None:
            desired = {str(Path(item['destination']).relative_to(existing_partial)):
                       sort.file_checksum(item['source']).hex() for item in sorting_plan + artwork_plan}
            if desired != sort.file_manifest(existing_partial):
                raise ValueError("Existing partial album has different files. Preserve both deliveries for review.")
        service.print(f"Library destinations verified: {len(sorting_plan)}")
        service.print(f"Album artwork destination: {artwork_plan[0]['destination']}")

        if any(not Path(item['destination']).is_relative_to(parent) for item in sorting_plan + artwork_plan):
            raise RuntimeError('The artist folder changed during planning.')
        # Confirm original staged files were not modified
        for source, expected_hash in original_hashes.items():
            current_hash = sort.file_checksum(source)
            if current_hash != expected_hash:
                raise RuntimeError(
                    f"Original file changed: {source.name}"
                )

        if service.completion_source_manifest(source_issue) != source_manifest:
            raise RuntimeError("Source payload, artwork, or provenance changed before publication.")
        # Optionally copy verified results into Music Library

        if commit:
            if auto:
                confirmed = True
            else:
                confirmation = service.input(
                    f"\nType IMPORT {album['album']} "
                    "to commit this album: "
                ).strip()
                confirmed = confirmation == f"IMPORT {album['album']}"

            if not confirmed:
                service.print("Library import cancelled.")
            else:
                merge_result = None
                try:
                    if reviewed_merge or (auto and plan.get('provenance') in
                            ('independently_verified', 'independently_verified_partial', 'source_consistent')
                            and plan.get('interpretation') is None):
                        import mixie_library_merge
                        if move_to:
                            import mixie_partial_folders
                            new_outputs = {Path(item['destination']).relative_to(purchase_folder).as_posix():
                                           sort.file_checksum(item['source']).hex()
                                           for item in sorting_plan + artwork_plan}
                            mixie_partial_folders.adopt(purchase_folder, move_to, purchase_before,
                                                       fingerprint=current_fingerprint, outputs=new_outputs)
                            for item in sorting_plan + artwork_plan:
                                item['destination'] = str(live_library_path(item['destination']))
                            purchase_reuse = {str(live_library_path(k)):v for k,v in purchase_reuse.items()}
                            purchase_repairs = {str(live_library_path(k)):v for k,v in purchase_repairs.items()}
                            purchase_comparisons = {str(live_library_path(k)):v for k,v in purchase_comparisons.items()}
                            purchase_folder = move_to
                        protected = service._receipt_protected_destinations(same_batch_receipts)
                        merge_options = {'protected': protected, 'purchase_repairs':purchase_repairs}
                        if reviewed_merge:
                            merge_options['reviewed_audio'] = True
                        if purchase:
                            current = sort.file_manifest(purchase_folder) if purchase_folder.exists() else {}
                            if current != purchase_before:
                                raise RuntimeError('The parent album changed after verifying the purchase.')
                            for rel, digest in purchase_before.items():
                                name = str(purchase_folder/rel)
                                if name in purchase_repairs:
                                    if repair_protected(Path(name)):
                                        raise ValueError('A new receipt now protects the library file awaiting tag repair.')
                                    continue
                                if name in protected and digest not in protected[name]:
                                    # Only claim the outputs of this purchase. A different
                                    # song in the parent directory keeps its historical pins.
                                    if name in purchase_reuse:
                                        comparison = purchase_comparisons.get(name, {})
                                        if (purchase_reuse[name] != digest or comparison.get('kind') != 'identical'):
                                            raise review.LibraryFileConflict(name, 'The saved checksum and current audio differ.')
                                        terminal.album_stage(f'{rel}: reverified identical audio, album slot, credits and cover. Refreshing the import receipt.')
                                    elif any(str(item['destination']) == name for item in sorting_plan + artwork_plan):
                                        if not any(str(item['destination']) == name and sort.file_checksum(item['source']).hex() == digest
                                                   for item in artwork_plan):
                                            raise review.LibraryFileConflict(name, 'The saved checksum differs from the verified output.')
                                    else:
                                        continue
                                protected[name] = {digest}
                            merge_options.update(purchase_reuse=purchase_reuse, purchase_repairs=purchase_repairs)
                        if service._import_first_enabled():
                            merge_options['allow_stale_receipt_reuse'] = True
                        merge_result = mixie_library_merge.commit_verified_audio_plan(
                            sorting_plan + artwork_plan,
                            (item['destination'] for item in sorting_plan),
                            **merge_options)
                        created, already_present = merge_result.created, merge_result.already
                    else:
                        created, already_present = sort.commit_verified_plan(
                            sorting_plan + artwork_plan
                        )

                    # Verify all committed tracks and artwork
                    for item in sorting_plan + artwork_plan:
                        destination = Path(item["destination"])

                        if not destination.is_file():
                            raise RuntimeError(
                                f"Missing library file: {destination}"
                            )

                        if sort.file_checksum(item["source"]) != \
                                sort.file_checksum(destination):
                            repair = purchase_repairs.get(str(destination))
                            if repair:
                                if (merge_result is None or str(destination) not in merge_result.upgraded
                                        or sort.file_checksum(destination).hex() != repair['after']):
                                    raise RuntimeError('Library tag repair failed final checksum verification.')
                            elif (merge_result is None or
                                    (str(destination) not in merge_result.reused_assets and
                                     (str(destination) not in merge_result.reused_stream or
                                      not (purchase_reuse.get(str(destination)) == sort.file_checksum(destination).hex()
                                           or mixie_library_merge.identical_encoded_audio(item["source"], destination)
                                           or reviewed_merge and reviewed_same_audio(item["source"], destination))))):
                                raise RuntimeError(
                                    f"Library verification failed: {destination}"
                                )

                    by_copy = {target.resolve(): source for source, target in copies.items()}
                    for item in sorting_plan:
                        owner = by_copy[Path(item['source']).resolve()]
                        if owner in labels_by_source:
                            service._verify_recording_tags(item['destination'], labels_by_source[owner])

                    service.print(
                        f"\nImported and verified "
                        f"{len(created)} new files, "
                        f"{len(already_present)} already verified."
                    )
                    service.print("Staged inputs retained until the album ZIP verifies.")

                    # Pin explicit source -> output evidence; a file count is not proof.
                    files = {str(Path(item["destination"]).resolve()): sort.file_checksum(item["destination"]).hex()
                             for item in sorting_plan + artwork_plan}
                    input_map = {}
                    for item in sorting_plan:
                        source = by_copy[Path(item["source"]).resolve()]
                        relative = source.relative_to(staging_root).as_posix()
                        destination = str(Path(item["destination"]).resolve())
                        input_map[relative] = {"source_sha256": original_hashes[source].hex(),
                                               "destination": destination, "destination_sha256": files[destination],
                                               "identity": identities.get(str(source))}
                        if purchase_comparisons.get(destination, {}).get('kind') == 'owner_kept_library':
                            input_map[relative]['relationship'] = 'different_audio_owner_kept_library'
                    if service.completion_source_manifest(source_issue) != source_manifest:
                        raise RuntimeError("Source payload or provenance changed during import; completion refused.")
                    evidence = {"provenance": plan.get("provenance", "legacy_plan"),
                                "interpretation": plan.get("interpretation"),
                                "decisions": plan.get("reviewed_decision"),
                                "source_fingerprint": current_fingerprint,
                                "partial": plan.get("partial", False), "release_totals": full_totals,
                                "source_confidence": plan.get("source_confidence"), "catalog_search": plan.get("catalog_search"),
                                "numbering_totals": approved_totals}
                    if edition:
                        evidence['edition'] = edition
                    if identity:
                        evidence['folder_identity'] = identity
                    if purchase:
                        import mixie_album_purchase
                        mixie_album_purchase.preserved(purchase_folder, purchase_before, files, purchase_repairs)
                        evidence['album_purchase'] = {'folder':str(purchase_folder),
                            'verified_outputs':dict(files), 'supplied_tracks':len(originals), 'folder_merge_version':1,
                            'existing_tracks_reused':len(purchase_reuse), 'audio_comparisons':purchase_comparisons, 'repaired_tracks':{
                                path:{k:v for k,v in change.items() if k != 'source'}
                                for path,change in purchase_repairs.items()}}
                    if source_text:
                        evidence['source_label_repairs'] = [
                            {'file':p['path'].relative_to(staging_root).as_posix(),'field':p['field'],
                             'old':p['previous'],'new':p['value']} for p in source_text]
                    if label_changes:
                        evidence['recording_tag_corrections'] = [
                            {'track': change['path'].relative_to(staging_root).as_posix(),
                             'field': change['field'], 'old': change['previous'], 'new': change['value'],
                             'recording_ids': change['recording_ids'], 'basis': change['basis'], 'source': recording_tags.SOURCE}
                            for change in label_changes]
                    if plan.get("audits") and not service._import_first_enabled():
                        evidence["identity_release"] = review.issue_details(plan["audits"], plan.get("evaluations", []), "Committed interpretation evidence.")
                    receipt = service.CommitReceipt(files, input_map=input_map, source_manifest=source_manifest,
                        asset_outputs={str(Path(item["destination"]).resolve()): files[str(Path(item["destination"]).resolve())]
                                       for item in artwork_plan}, evidence=review._json_safe(evidence))
                except BaseException as error:
                    if hasattr(error,'incoming') and hasattr(error,'destination'):
                        originals_by_copy = {str(copy):str(source) for source,copy in copies.items()}
                        error.incoming = originals_by_copy.get(error.incoming,error.incoming)
                    if merge_result is not None:
                        merge_result.rollback()
                    raise

        service.print(f"\nWorking copies verified: {len(copies)}")
        service.print(f"Metadata frame writes: {writes}")
        service.print("Artwork verified on every working copy.")
        service.print("Original staged files unchanged.")
    service.print("Temporary copies cleaned up.")
    return receipt
