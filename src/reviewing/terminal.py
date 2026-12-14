"""Edit and inspect review choices from the command line."""
from copy import deepcopy
from mutagen import MutagenError
from pathlib import Path
import hashlib
import json
import review
import tag


def choose_artwork_resolution(service, issue):
    details = (
        issue.get("artwork_details")
        or issue.get("details", {})
    )

    if details.get("kind") != "artwork_conflict":
        return False

    candidates = details.get("candidates", [])

    if not candidates:
        service.print("No artwork candidates available.")
        return False

    original_fingerprint = service._approval_fingerprint(issue)
    service.print("\nM.I.X.I.E. - Artwork Review")
    service.print("Local artwork could not be verified automatically.")

    for index, candidate in enumerate(candidates, 1):
        candidate_path = Path(candidate["path"])
        try:
            label = candidate_path.relative_to(tag.staging_folder)
        except ValueError:
            label = candidate_path.name
        service.print(f"{index}. {review._shown(label)}")
    service.print("Choose the cover you recognize. No cover is recommended without your confirmation.")
    service.print("0. Postpone artwork choice")

    try:
        choice = service.input("\nSelect artwork: ").strip()
    except (KeyboardInterrupt, EOFError):
        return False

    if choice == "0":
        return False

    if not choice.isdigit() or not 1 <= int(choice) <= len(candidates):
        service.print("Invalid selection.")
        return False

    candidate = candidates[int(choice) - 1]
    path = Path(candidate["path"]).resolve()

    if not path.is_file() or not path.is_relative_to(
        tag.staging_folder.resolve()
    ):
        raise ValueError("Artwork is no longer available.")

    data = path.read_bytes()

    if (
        len(data) > 20_000_000
        or hashlib.sha256(data).hexdigest() != candidate["sha256"]
    ):
        raise ValueError("Artwork changed since review.")

    if service.review_fingerprint(issue) != original_fingerprint:
        raise ValueError("Source changed during artwork approval.")
    issue["artwork_decision"] = {
        "kind": "local_artwork",
        "path": str(path),
        "sha256": candidate["sha256"],
        "release_ids": details["release_ids"],
        "status": "pending_application"
    }
    issue["source_fingerprint"] = original_fingerprint
    service.print("Artwork approval saved.")
    return True


def choose_required_metadata_resolution(service, issue):
    details = issue.get("details", {})
    if details.get("kind") != "required_metadata":
        return False
    needed = details.get("fields", [])
    if not needed or any(field not in ("date", "genre") for field in needed):
        raise ValueError("Unrecognized required metadata fields.")
    original_fingerprint = service._approval_fingerprint(issue)
    service.print("\nM.I.X.I.E. - Required Metadata Review")
    selected = dict(issue.get("manual_fields") or {})
    for field in needed:
        service.print(f"{field.title()} needs a known value; no value will be guessed.")
        service.print(f"1. Enter a {field} you know is correct")
        service.print("0. Postpone — recommended if you are unsure")
        try:
            value = service.input(f"Choose {field} action (0 = postpone): ").strip()
            if value == "1":
                value = service.input(f"Enter {field} (0 or blank = postpone): ").strip()
        except (KeyboardInterrupt, EOFError):
            return False
        if value in ("", "0") or value.casefold() == "postpone":
            return False
        selected[field] = value
    try:
        selected = tag.validate_manual_metadata(selected)
    except (ValueError, TypeError) as error:
        service.print(f"Metadata choice not saved: {error}")
        return False
    if service.review_fingerprint(issue) != original_fingerprint:
        raise ValueError("Source changed during required metadata approval.")
    issue["manual_fields"] = selected
    issue["source_fingerprint"] = original_fingerprint
    service.print("Approved metadata saved; staged originals unchanged.")
    return True


def _uniform_album_metadata_paths(service, issue, field, existing, selected_path):
    """Allow a field-wide choice only when every staged track has the same source value.

    Never widen an approval using just the current conflict's track. All album
    members must be independently present, inside staging, and uniform.
    """
    if field not in ("album", "album_artist") or len(existing) != 1:
        return ()
    relatives = issue.get("tracks") or []
    if not isinstance(relatives, (list, tuple)) or len(relatives) < 2:
        return ()
    root = Path(tag.staging_folder).resolve()
    paths = []
    try:
        for relative in relatives:
            if not isinstance(relative, str):
                return ()
            path = Path(relative)
            if (path.is_absolute() or len(path.parts) < 2
                    or path.parts[0] != issue.get("import_name")
                    or any(part in (".", "..") for part in path.parts)):
                return ()
            source = root / path
            if source.is_symlink() or not source.is_file():
                return ()
            resolved = source.resolve()
            if not resolved.is_relative_to(root):
                return ()
            # Reject symlinked ancestors even when they point back into staging.
            parent = source.parent
            while parent != root:
                if parent.is_symlink() or parent == parent.parent:
                    return ()
                parent = parent.parent
            metadata = tag.read_track_metadata(source)
            if metadata is None or tuple(metadata.get(field, ())) != (existing[0],):
                return ()
            paths.append(resolved)
    except (OSError, RuntimeError, ValueError, TypeError):
        return ()
    if len(set(paths)) != len(paths) or selected_path not in paths:
        return ()
    return tuple(paths)


def choose_metadata_resolution(service, issue):
    details = issue.get("details", {})

    if details.get("kind") != "metadata_conflict":
        service.print("\nThis issue does not have a metadata choice yet.")
        return False

    existing = details["existing_values"]
    reference = details["reference_value"]
    field = details["field"]

    numbering = field in tag._NUMBERING_FIELDS
    if len(existing) != 1 and not numbering:
        service.print("\nMultiple existing values require interpretation review.")
        return False
    original_fingerprint = service._approval_fingerprint(issue)
    path = details.get("path")
    if path is None and details.get("track"):
        candidates = [relative for relative in issue["tracks"]
                      if Path(relative).name == details["track"]]
        if len(candidates) == 1:
            path = str((Path(tag.staging_folder) / candidates[0]).resolve())
    source_path = Path(path).resolve() if path is not None else None
    bulk_paths = service._uniform_album_metadata_paths(issue, field, existing, source_path)

    service.print(f"\nMetadata disagreement: {field.replace('_', ' ').title()}")
    if source_path is not None:
        service.print(f"Source track: {review._shown(source_path.name)}")
    current_label = "; ".join(review._shown(value) for value in existing) or "not set"
    service.print(f"1. Keep existing: {current_label}")
    service.print(f"2. Use matched release: {review._shown(reference)}")
    service.print("3. Enter a value you know is correct")
    service.print("0. Postpone this choice")
    if numbering:
        service.print("Recommended: 2 only if this is the right release; otherwise postpone or change the album mapping.")
    else:
        service.print("Recommended: compare the two values; postpone rather than guessing about an artist or edition.")

    while True:
        try:
            choice = service.input("\nSelect an option: ").strip()
        except (KeyboardInterrupt, EOFError):
            return False

        if choice == "1":
            if not existing:
                service.print("No existing value is available to keep.")
                continue
            selected = existing[0]
        elif choice == "2":
            selected = reference
        elif choice == "3":
            try:
                selected = service.input("Enter your preferred value (0 or blank = postpone): ").strip()
            except (KeyboardInterrupt, EOFError):
                return False
            if selected in ("", "0") or selected.casefold() == "postpone":
                return False
        elif choice == "0":
            return False
        else:
            service.print("Invalid selection.")
            continue

        if numbering and selected != reference:
            service.print("Numbering must agree with the chosen release mapping; use interpretation review to change that mapping.")
            return False
        # A full-album selection is a separate, explicit approval. An earlier
        # track-specific approval with a different value must never be overridden.
        decision_path = str(source_path) if source_path is not None else None
        if bulk_paths:
            earlier = [item for item in service._issue_decisions(issue)
                       if item.get("field") == field and item.get("path") is not None]
            incompatible = any(
                (Path(item["path"]).resolve() not in bulk_paths
                 or item.get("value") != selected
                 or item.get("existing_value") != existing[0]
                 or item.get("reference_value") != reference)
                for item in earlier
            )
            if incompatible:
                service.print("Existing track-specific approvals differ. This choice stays track-specific;"
                      " change earlier choices explicitly before applying it across the album.")
            else:
                service.print(f"\nAll {len(bulk_paths)} album tracks have the same original {field.replace('_', ' ')} value.")
                service.print(f"1. Apply {review._shown(selected)} to all {len(bulk_paths)} tracks")
                service.print(f"2. Apply only to {review._shown(source_path.name)}")
                service.print("0. Postpone without saving this choice")
                try:
                    scope = service.input("Choose approval scope (0 = postpone): ").strip()
                except (KeyboardInterrupt, EOFError):
                    return False
                if scope == "0":
                    return False
                if scope == "1":
                    decision_path = None
                elif scope != "2":
                    service.print("Invalid scope. Choice not saved.")
                    return False
        elif source_path is not None and field in ("album", "album_artist"):
            service.print("This choice applies only to the shown track; other tracks may need review.")
        if service.review_fingerprint(issue) != original_fingerprint:
            raise ValueError("Source changed during metadata approval.")
        decision = {"field": field, "value": selected,
                    "existing_value": list(existing) if numbering else existing[0],
                    "reference_value": reference, "status": "pending_application",
                    "source_fingerprint": original_fingerprint}
        if decision_path is not None:
            decision["path"] = decision_path
        previous = service._issue_decisions(issue)
        previous = [item for item in previous if (item.get("path"), item["field"]) != (decision.get("path"), field)]
        issue["decisions"] = previous + [decision]
        issue["decision"] = decision  # Keep old queue readers compatible.
        issue["source_fingerprint"] = original_fingerprint
        service.print(f"\nChoice saved: {review._shown(selected)}")
        if decision_path is None:
            if bulk_paths:
                service.print(f"Approval scope: all {len(bulk_paths)} album tracks.")
            else:
                service.print("Approval scope: field-wide legacy choice.")
        else:
            service.print(f"Approval scope: {review._shown(Path(decision_path).name)} only.")
        service.print("No audio files have been modified.")
        return True


def _choose_album_interpretation(service, issue, issues, *, focus=None):
    """Expose full interpretation review without discarding the original conflict."""
    fingerprint = service.review_fingerprint(issue)
    working = deepcopy(issue)
    details = working.get("details", {})
    if ((details.get("kind") == "provider_unavailable" and details.get("tracks"))
            or (details.get("kind") == "metadata_conflict"
                and details.get("tracks") and details.get("releases"))):
        details["kind"] = "identity_release"
    elif working.get("details", {}).get("kind") != "identity_release":
        audits = []
        for relative in issue["tracks"]:
            path = Path(tag.staging_folder) / relative
            audits.append({"path": path, "status": "needs_review", "details": None,
                           "reason": issue["reason"], "existing": tag.read_track_metadata(path)})
        working["details"] = review.issue_details(audits, [], issue["reason"])

    def checkpoint(snapshot):
        if service.review_fingerprint(issue) != fingerprint:
            raise ValueError("Source changed while reviewing; fresh approval is required.")
        fields = ("chosen_edition", "interpretation", "source_fingerprint", "review_status", "apply_problem")
        previous = {field: deepcopy(issue[field]) for field in fields if field in issue}
        try:
            for field in ("interpretation", "source_fingerprint"):
                if field in snapshot:
                    issue[field] = deepcopy(snapshot[field])
            if snapshot.get("chosen_edition"):
                issue["chosen_edition"] = snapshot["chosen_edition"]
            elif "release_id" in (snapshot.get("interpretation") or {}):
                issue.pop("chosen_edition", None)
            interpretation = issue.get("interpretation") or {}
            approved = (interpretation.get("status") == "pending_application"
                        and interpretation.get("user_approved") is True)
            issue["review_status"] = "reviewed" if approved else "needs_review"
            if approved:
                issue.pop("apply_problem", None)
            service.save_review_queue(issues)
        except BaseException:
            # A failed durable save cannot leave an in-memory approval behind.
            for field in fields:
                issue.pop(field, None)
            issue.update(previous)
            raise

    return review.choose_interpretation(working, fingerprint, save=checkpoint, **({"focus": focus} if focus else {}))


def _retire_metadata_choices(service, issue):
    """Retain old approvals as history only after an explicit reset request."""
    if service.input("Type CLEAR to retire earlier metadata choices, or Enter to keep them: ").strip() != "CLEAR":
        return False
    previous = {field: issue[field] for field in ("decision", "decisions", "manual_fields") if field in issue}
    if previous:
        issue.setdefault("decision_history", []).append(deepcopy(previous))
        for field in previous:
            issue.pop(field)
    return bool(previous)


def _offline_album_review_rows(service, issue):
    """Read every source tag once, without provider I/O or mutating staging."""
    root = Path(tag.staging_folder).resolve()
    name = issue.get("import_name")
    relatives = issue.get("tracks")
    if (not isinstance(name, str) or not name or not isinstance(relatives, list)
            or not relatives or len(set(relatives)) != len(relatives)):
        raise ValueError("Invalid album review inventory.")
    rows = []
    for relative in relatives:
        if not isinstance(relative, str):
            raise ValueError("Invalid source path in review inventory.")
        part = Path(relative)
        if (part.is_absolute() or len(part.parts) < 2 or part.parts[0] != name
                or any(component in (".", "..") for component in part.parts)):
            raise ValueError("Unsafe review source path.")
        source = root / part
        current = source
        while current != root:
            if current.is_symlink() or current == current.parent:
                raise ValueError("Symlink in review source path.")
            current = current.parent
        if not source.is_file() or not source.resolve().is_relative_to(root):
            raise ValueError("Review source is missing or outside staging.")
        metadata = tag.read_track_metadata(source)
        if metadata is None:
            raise ValueError("Review source metadata is unreadable.")
        rows.append(metadata)
    return rows


def _show_album_review_worklist(service, issue, rows=None):
    """Human-first, offline summary of issues known before final processing."""
    if rows is None:
        rows = service._offline_album_review_rows(issue)
    service.print(f"\n=== Album checklist: {review._shown(issue['album'])} ===")
    service.print(f"Tracks: {len(rows)} | Source tags are read-only | No provider request")
    service.print("Shared original tags (blank fields can be filled only from unanimous values):")
    saved = issue.get("manual_fields") or {}
    for field, label in (("album", "Album"), ("album_artist", "Album artist"),
                         ("date", "Date"), ("genre", "Genre")):
        counts = {}
        missing = 0
        for row in rows:
            values = row.get(field) or ()
            if len(values) != 1 or not values[0].strip():
                missing += 1
            else:
                counts[values[0]] = counts.get(values[0], 0) + 1
        if field in saved:
            summary = f"USER CHOICE: {saved[field]} (all tracks on working copies)"
        elif len(counts) == 1:
            summary = f"{next(iter(counts))} ({missing} missing)"
        elif not counts:
            summary = f"not set on any track ({missing} missing)"
        else:
            summary = f"CONFLICT: {len(counts)} distinct values ({missing} missing)"
        service.print(f"  {label}: {review._shown(summary)}")
    if all(not row.get("album_artist") for row in rows):
        artist_hint = service._suggest_album_artist(rows) or service._suggest_compilation_album_artist(rows)
        if artist_hint:
            service.print(f"  Suggested album artist: {review._shown(artist_hint)} "
                  "[album context; not independently verified]")
    if all(not row.get("genre") for row in rows) and "genre" not in saved:
        artist_hint = service._suggest_album_artist(rows)
        if artist_hint:
            genre_hint = service._catalog_genre_hint({"tracks": rows}, artist_hint)
            if genre_hint:
                service.print(f"  Suggested genre: {review._shown(genre_hint)} "
                      "[consistent with other albums by this artist; not independently verified]")
    missing_totals = sum(not tag.get_track_totals(row) or not tag.get_disc_totals(row) for row in rows)
    service.print(f"  Track/disc totals incomplete in {missing_totals}/{len(rows)} tracks;")
    service.print("  final values require a full verified release or explicit approved totals.")
    details = issue.get("details") or {}
    kind = details.get("kind")
    if kind in ("identity_release", "provider_unavailable"):
        tracks = details.get("tracks") or []
        uncertain = [r for r in tracks if (r.get("assessment") or {}).get("status", r.get("status"))
                     not in ("verified", "preliminary_match")]
        service.print(f"  Recording identities needing attention: {len(uncertain)}")
        service.print(f"  Potential release editions recorded: {len(details.get('releases') or [])}")
    elif kind == "metadata_conflict":
        service.print(f"  Known metadata conflict: {review._shown(details.get('field', 'unknown'))}")
    elif kind == "artwork_conflict" or issue.get("artwork_details"):
        service.print("  Local artwork selection requires confirmation")
    elif kind == "required_metadata":
        pending = [field for field in details.get("fields", ()) if field not in saved]
        if pending:
            service.print("  Required values still missing: " + ", ".join(pending))
        else:
            service.print("  Saved required metadata choice; final processing still needs verification.")
    # A deferred album has not reached the normal proposal writer; make its
    # saved audio evidence visible without treating a suggestion as approval.
    if kind in ("identity_release", "provider_unavailable") and isinstance(details.get("tracks"), list):
        review.show_tag_suggestions(details["tracks"])
    elif kind == "metadata_conflict":
        service.print(f"  Current {review._shown(details.get('field', '?'))}: {review._shown(details.get('existing_values'))}")
        service.print(f"  Suggested {review._shown(details.get('field', '?'))}: {review._shown(details.get('reference_value'))}")
    for decision in service._issue_decisions(issue):
        selected = decision.get("path")
        scope = (f"{review._shown(Path(selected).name)} only" if selected else "album-wide")
        service.print(f"  Saved metadata choice ({scope}): "
              f"{review._shown(decision.get('field', '?'))} = "
              f"{review._shown(decision.get('value', '?'))}")
    service.print("Known blockers are shown here; final validation may uncover additional ones.")
    service.print("All decisions persist until you explicitly choose final processing.")


def _edit_offline_shared_metadata(service, issue, issues):
    """Edit album-wide date/genre without re-identifying or processing tracks."""
    fingerprint = service.review_fingerprint(issue)
    while True:
        rows = service._offline_album_review_rows(issue)
        service._show_album_review_worklist(issue, rows)
        service.print("\n1. Set / correct release date for this album")
        service.print("2. Set / correct genre for this album")
        service.print("3. Resolve the known metadata disagreement (if any)")
        service.print("4. Select known artwork (if already flagged)")
        service.print("5. Review recording identities and release (saves draft, no processing)")
        service.print("6. Edit song titles, artists and track/disc numbers (guided)")
        service.print("7. Edit album title and album artist (guided)")
        service.print("0. Return to album menu with every decision saved")
        try:
            choice = service.input("Review checklist action (0 = back): ").strip()
        except (KeyboardInterrupt, EOFError):
            return
        if choice == "0":
            return
        if choice in ("1", "2"):
            field = "date" if choice == "1" else "genre"
            selected = dict(issue.get("manual_fields") or {})
            current = selected.get(field)
            service.print(f"Current manual choice: {review._shown(current) if current else 'none'}")
            service.print("Enter a known correct value; '-' removes the manual choice; blank keeps it.")
            try:
                value = service.input(f"{field.title()} (Enter = keep): ").strip()
            except (KeyboardInterrupt, EOFError):
                continue
            if not value:
                continue
            if value == "-":
                selected.pop(field, None)
            else:
                selected[field] = value
            try:
                selected = tag.validate_manual_metadata(selected)
            except (TypeError, ValueError) as error:
                service.print(f"Choice rejected: {error}")
                continue
            if service.review_fingerprint(issue) != fingerprint:
                raise ValueError("Source changed during review; choices were not saved.")
            issue["manual_fields"] = selected
            issue["source_fingerprint"] = fingerprint
            service.save_review_queue(issues)
            service.print("Saved as a user-approved album-wide choice; originals untouched.")
        elif choice == "3":
            if (issue.get("details") or {}).get("kind") != "metadata_conflict":
                service.print("No recorded metadata conflict to approve; no approval invented.")
            elif service.choose_metadata_resolution(issue):
                service.save_review_queue(issues)
        elif choice == "4":
            details = issue.get("artwork_details") or issue.get("details") or {}
            if details.get("kind") != "artwork_conflict":
                service.print("No verified artwork review choices have been prepared yet.")
            else:
                temporary = issue.get("details")
                approved = False
                try:
                    issue["details"] = details
                    approved = service.choose_artwork_resolution(issue)
                finally:
                    issue["details"] = temporary
                if approved:
                    service.save_review_queue(issues)
        elif choice in ("5", "6", "7"):
            service.print("Opening guided tag review. Choose 1 for songs or 3 for album details.")
            service.print("Save a draft or explicitly APPROVE; originals are never edited.")
            service._choose_album_interpretation(issue, issues)
        else:
            service.print("Choose a numbered action or 0 to return.")


def review_queue_menu(service, issues):
    selected = None

    while True:
        if not issues:
            service.print("\nMIXIE: All pending reviews completed!")
            return

        # Show the album list only when requested
        if selected is None:
            service.print("\n================================")
            service.print("  M.I.X.I.E. - Review Queue")
            service.print("================================")

            for number, entry in enumerate(issues, 1):
                waiting = " — waiting for online checks" if entry.get("details", {}).get("kind") == "provider_unavailable" else ""
                service.print(f"{number}. {review._shown(entry['album'])}{waiting}")

            service.print("0. Finish reviewing")

            try:
                choice = service.input(
                    "\nSelect album (Enter = first): "
                ).strip()
            except (KeyboardInterrupt, EOFError):
                return

            if choice == "0":
                service.print("Unresolved albums remain in staging.")
                return

            if not choice:
                selected = 0
            elif choice.isdigit() and 1 <= int(choice) <= len(issues):
                selected = int(choice) - 1
            else:
                service.print("Invalid selection.")
                continue

        selected %= len(issues)
        issue = issues[selected]
        service._invalidate_stale_choices(issue)
        kind = issue.get("details", {}).get("kind")

        service.print("\n================================")
        service.print(f"  Reviewing {selected + 1}/{len(issues)}")
        service.print("================================")
        service.print(f"Album: {review._shown(issue['album'])}")
        service.print(f"Import: {review._shown(issue['import_name'])}")
        service.print(f"Tracks: {len(issue['tracks'])}")
        if kind == "provider_unavailable":
            service.print("\nOnline verification was interrupted; this is not a rejected match.")
            service.print("Recommended: choose 1 to retry online checks later, or 0 to postpone. Other uncertainties may remain.")
        else:
            service.print(f"\nWhy this needs attention: {review._shown(issue['reason'])}")
            service.print("Recommended: review the choices below; postpone if you are unsure.")

        # Review starts with one offline inventory, not an immediate question
        # or a full provider/identity re-run. Decisions are edited and saved
        # explicitly; processing is a separate menu action.
        try:
            service._show_album_review_worklist(issue)
        except (OSError, ValueError, TypeError, MutagenError) as error:
            service.print(f"Offline checklist unavailable: {error}")
            service.print("Saved review evidence is retained; no processing was started.")

        while True:
            kind = issue.get("details", {}).get("kind")
            service.print("\nReview choices can be saved together under option 7 without reprocessing.")
            service.print("1. " + ("Retry online checks (recommended)" if kind == "provider_unavailable" else "Final processing / validate saved choices"))
            service.print("2. Review song identities and album choices")
            service.print("3. Change a saved choice")
            service.print("4. Postpone this album and see the next one")
            service.print("5. Return to the album list")
            service.print("6. Advanced technical details")
            service.print("7. View suggested tag edits / edit song and album tags OFFLINE")
            service.print("0. Finish reviewing — keep unresolved albums and drafts")
            try:
                command = service.input("\nChoose album action (0 = postpone and finish): ").strip().casefold()
                command = {"1": "p", "2": "i", "3": "c", "4": "", "5": "m", "6": "details", "7": "checklist"}.get(command, command)
            except (KeyboardInterrupt, EOFError):
                service.print("\nReview postponed.")
                return

            if command == "checklist":
                try:
                    service._edit_offline_shared_metadata(issue, issues)
                except (ValueError, OSError) as error:
                    service.print(f"Cannot open album checklist: {error}")
                continue

            if command == "details":
                service.print(json.dumps(review._json_safe(issue.get("details", {})), ensure_ascii=True, indent=2))
                service.print("Advanced aliases: process / p, i (interpret), c (change), m (album list).")
                continue

            if command == "0":
                service.print("Unresolved albums remain in staging.")
                return

            if command == "m":
                selected = None
                break

            if command == "":
                selected = (selected + 1) % len(issues)
                break


            if command == "i":
                service._choose_album_interpretation(issue, issues)
                continue

            if command == "c":
                choices = {
                    "4": ("Recording/release interpretation", lambda selected_issue: service._choose_album_interpretation(selected_issue, issues)),
                    "5": ("Retire earlier metadata approvals", service._retire_metadata_choices),
                }

                if kind == "metadata_conflict":
                    choices["1"] = (
                        "Metadata", service.choose_metadata_resolution
                    )

                if (
                    kind == "artwork_conflict"
                    or issue.get("artwork_details", {}).get("kind")
                        == "artwork_conflict"
                ):
                    choices["2"] = (
                        "Artwork", service.choose_artwork_resolution
                    )

                if kind == "required_metadata":
                    choices["3"] = (
                        "Required metadata", service.choose_required_metadata_resolution
                    )

                if not choices:
                    service.print("No editable choices for this issue yet.")
                    continue

                if len(choices) == 1:
                    callback = next(iter(choices.values()))[1]
                else:
                    service.print("\nWhich decision would you like to change?")
                    for number, (label, _) in choices.items():
                        service.print(f"{number}. {label}")
                    service.print("0. Postpone changing this choice")
                    try:
                        selection = service.input(
                            "Choice (0 or Enter to postpone): "
                        ).strip()
                    except (KeyboardInterrupt, EOFError):
                        continue

                    if selection not in choices:
                        service.print("Choice change cancelled.")
                        continue

                    callback = choices[selection][1]

                try:
                    if callback(issue):
                        service.save_review_queue(issues)
                        service.print("Updated choice saved.")
                except Exception as error:
                    service.print(f"Review choice failed: {error}")

                continue

            if command in ("p", "process"):

                completed = False

                try:
                    completed = service.finalize_reviewed_album(
                        issue, issues, allow_source_cleanup=(issue.get('review_status') == 'reviewed'
                            and (issue.get('interpretation') or {}).get('user_approved') is True)
                    )

                except (review.AlbumReviewRequired, service.ProviderUnavailable) as error:
                    issue["details"] = error.details
                    issue["reason"] = str(error)
                    issue["error_type"] = type(error).__name__
                    service.save_review_queue(issues)
                    if not isinstance(error, service.ProviderUnavailable):
                        service._choose_album_interpretation(issue, issues)
                    else:
                        service.print("Online checks are still unavailable. Recommended: postpone and retry later.")

                except tag.RequiredMetadataReview as error:
                    issue["details"] = {"kind": "required_metadata", "fields": error.fields}
                    issue["reason"] = str(error)
                    service.save_review_queue(issues)
                    if service.choose_required_metadata_resolution(issue):
                        service.save_review_queue(issues)

                except tag.MetadataConflictError as error:
                    if issue.get("details", {}).get("kind") == "artwork_conflict":
                        issue["artwork_details"] = issue["details"]

                    issue["details"] = {
                        "kind": "metadata_conflict",
                        "field": error.field,
                        "existing_values": error.existing,
                        "reference_value": error.expected,
                        "track": Path(error.path).name,
                        "path": error.path
                    }
                    issue["reason"] = str(error)
                    issue["error_type"] = type(error).__name__

                    service.save_review_queue(issues)
                    service.print("\nMetadata approval required.")

                    if service.choose_metadata_resolution(issue):
                        service.save_review_queue(issues)
                        service.print("Choice saved. Choose 1 to process when ready.")

                except service.ArtworkReviewRequired as error:
                    issue["artwork_details"] = {
                        "kind": "artwork_conflict",
                        "candidates": error.candidates,
                        "release_ids": error.release_ids
                    }
                    service.save_review_queue(issues)

                    service.print("\nAdditional artwork approval required.")

                    if service.choose_artwork_resolution(issue):
                        service.save_review_queue(issues)
                        service.print("Artwork choice saved. Review any other known issues before final processing.")
                        service.print("No automatic reprocessing was started.")

                except (Exception, KeyboardInterrupt) as error:
                    service.print(f"\nProcessing stopped: {error}")
                    service.print("Album remains pending unless completed.")

                if completed:
                    # The completed album has been removed from issues.
                    # Its successor now occupies the same position.
                    if not issues:
                        service.print("\nAll reviews completed!")
                        return

                    selected %= len(issues)
                    break

                continue

            service.print("Invalid option.")
