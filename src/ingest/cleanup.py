"""Check earlier quarantine receipts before completing an interrupted source cleanup."""
from mixie_partial_folders import live_path as live_library_path
from pathlib import Path
import constants
import hashlib
import json
import sort
import tag
import tempfile


def auto_quarantine_archived_completed(service, originals_zip, library_zip, *, allow_source_cleanup=False, import_name=None):
    """Safely quarantine fully completed imports only with explicit authorization."""
    if type(allow_source_cleanup) is not bool:
        raise ValueError('Source cleanup authorization must be an explicit boolean.')
    if not allow_source_cleanup:
        return service.CleanupResults()
    try:
        ledger = service.load_completed_reviews()
        staging = tag.staging_folder.resolve()
        completed = {}

        for key, album in tag.group_staged_albums().items():
            if import_name is not None and key[0] != import_name:
                continue
            issue = {
                "import_name": key[0],
                "album": album["album"],
                "tracks": [
                    Path(track["path"]).resolve()
                    .relative_to(staging).as_posix()
                    for track in album["tracks"]
                ]
            }

            if service.is_review_complete(issue, ledger):
                manifest = service.completion_source_manifest(issue)
                relatives = [Path(path).relative_to(issue["import_name"]).as_posix() for path in issue["tracks"]]
                completed[key] = service._payload_completion_entry(ledger, issue["import_name"], relatives,
                    manifest["payload_hashes"], manifest["provenance"])["receipt"]

        if not completed:
            return []

        # The sorter verifies archives, receipts and every
        # original file again before moving anything.
        # Run both cleanup routes independently. A failure in one
        # must not hide a successful quarantine in the other.
        moved = service.CleanupResults()

        for label, operation in (
            ("Archive-backed", sort.quarantine_archived_cleanup),
            ("Inbox-backed", sort.quarantine_inbox_cleanup),
        ):
            try:
                moved.extend(operation(
                    completed,
                    originals_zip,
                    library_zip,
                    approved=True
                ))
            except Exception as error:
                moved.errors.append(str(error))
                service.print(f"{label} cleanup deferred: {error}")

        return moved


    except Exception as error:
        service.print(f"\nAutomatic cleanup deferred: {error}")
        service.print("Originals and staged files retained for safety.")
        return service.CleanupResults(errors=[str(error)])


def verify_archived_purge_candidates(service):
    """Verify quarantined imports before permitting any purge."""
    from collections import defaultdict
    import shutil
    import zipfile
    import constants

    backup = (
        Path(sort.script_folder)
        / constants.backup_folder_name
    ).resolve()
    root = backup / ".cleanup-quarantine"

    if not root.exists():
        return []

    if root.is_symlink() or not root.is_dir():
        raise ValueError("Unsafe quarantine directory.")

    ledger = service.load_completed_reviews()
    pending = {
        issue["import_name"]
        for issue in service.load_review_queue()
    }

    library = Path(sort.music_library_folder).resolve()
    live_files = sort.file_manifest(library)
    ready = []

    for folder in sorted(root.iterdir()):
        if not folder.name.startswith(".mixie-archived-"):
            continue

        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("Unsafe quarantine folder.")

        # Refuse unexpected files, including interrupted operations.
        if {p.name for p in folder.iterdir()} != {
            "recovery.json", "staging"
        }:
            raise RuntimeError(
                f"Unexpected quarantine contents: {folder}"
            )

        journal = folder / "recovery.json"
        held = folder / "staging"

        if journal.is_symlink() or held.is_symlink():
            raise ValueError("Unsafe quarantine contents.")

        with journal.open(encoding="utf-8") as file:
            record = json.load(file)

        provenance = sort.validate_cleanup_provenance(record)
        name = record.get("import_name")

        if (
            record.get("version") != 1
            or not isinstance(name, str)
            or name in ("", ".", "..")
            or Path(name).name != name
            or "/" in name or "\\" in name
        ):
            raise ValueError("Invalid quarantine identity.")

        stage = Path(sort.staging_folder).resolve() / name

        if (
            record.get("original_staging_path") != str(stage)
            or stage.exists()
            or stage.is_symlink()
            or name in pending
        ):
            raise RuntimeError(
                f"Import not safe to purge: {name}"
            )

        staged = sort.file_manifest(held)

        if not staged or staged != record["staged_hashes"]:
            raise RuntimeError(
                f"Quarantine checksum mismatch: {name}"
            )

        # Verify the original ZIP still contains every staged file.
        bulk = Path(record["original_archive"])
        source_name = record["archived_source"]

        if (
            bulk.is_symlink()
            or bulk.resolve() != backup / "OriginalDownloads-Bulk.zip"
            or not service._safe_component(source_name)
            or (provenance is None and source_name != f"{name}.zip")
        ):
            raise RuntimeError(
                f"Invalid archived original: {name}"
            )

        archived = sort.zip_manifest(bulk)

        if archived.get(source_name) != record["archived_source_hash"]:
            raise RuntimeError(
                f"Original ZIP checksum mismatch: {name}"
            )

        with zipfile.ZipFile(bulk) as outer:
            with tempfile.TemporaryFile() as temporary:
                with outer.open(source_name) as source:
                    shutil.copyfileobj(
                        source, temporary, 1024 * 1024
                    )
                temporary.seek(0)
                original_files = sort.zip_manifest(temporary)

        if original_files != staged:
            raise RuntimeError(
                f"Archived originals differ: {name}"
            )

        snapshot = Path(record["library_snapshot"])

        if (
            snapshot.is_symlink()
            or snapshot.resolve().parent != backup
            or not snapshot.name.startswith("MusicLibrary-")
            or snapshot.suffix.lower() != ".zip"
        ):
            raise RuntimeError("Invalid library snapshot.")

        saved_files = sort.zip_manifest(snapshot)

        if saved_files != live_files:
            raise RuntimeError("Library snapshot differs from library.")

        # V2 has already proved exact source coverage; original tags are not authority.
        provenance = service._quarantine_completion_gate(record, ledger)
        albums = defaultdict(list, service._completed_payload_groups(record, ledger))

        for relative in (() if albums else staged):
            if Path(relative).suffix.lower() not in (
                constants.music_file_types
            ):
                continue

            track = tag.read_track_metadata(held / relative)

            if track is None:
                raise RuntimeError(f"Unreadable audio: {relative}")

            names = {
                value.strip()
                for value in track["album"]
                if value.strip()
            }

            if len(names) != 1:
                raise RuntimeError(
                    f"Ambiguous album metadata: {relative}"
                )

            album_key = " ".join(
                next(iter(names)).casefold().split()
            )
            albums[album_key].append(relative)

        if not albums:
            raise RuntimeError(f"No validated albums: {name}")

        for album_key, tracks in albums.items():
            entry = service._payload_completion_entry(ledger, name, tracks, staged, provenance)

            receipt = entry.get("receipt")

            if (
                not isinstance(receipt, dict)
                or len(receipt) < len(tracks) + 1
            ):
                raise RuntimeError(
                    f"Incomplete receipt: {album_key}"
                )

            for destination, digest in receipt.items():
                path = live_library_path(destination)

                if path.is_symlink() or not path.is_file():
                    raise RuntimeError(
                        f"Missing committed file: {destination}"
                    )

                relative = path.resolve().relative_to(
                    library
                ).as_posix()

                if (
                    live_files.get(relative) != digest
                    or saved_files.get(relative) != digest
                ):
                    raise RuntimeError(
                        f"Receipt mismatch: {relative}"
                    )

        ready.append({
            "name": name,
            "folder": folder,
            "files": len(staged),
            "albums": len(albums)
        })

        service.print(
            f"PURGE READY: {name} "
            f"({len(albums)} albums, {len(staged)} files)"
        )

    service.print("\nVERIFICATION ONLY: Nothing deleted.")
    return ready


def purge_verified_archived_quarantine(service, approved=False):
    """Purge archive-backed staging duplicates with restart recovery."""
    import os
    import shutil
    import tempfile
    import zipfile

    backup = Path(sort.script_folder) / constants.backup_folder_name
    root = backup / ".cleanup-quarantine"

    if backup.is_symlink() or root.is_symlink():
        raise RuntimeError("Unsafe backup path.")

    backup = backup.resolve()
    root = root.resolve()

    if not root.exists():
        return []

    if not root.is_dir():
        raise RuntimeError("Invalid quarantine directory.")

    def sync_dir(path):
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save_json(path, data):
        fd, temporary = tempfile.mkstemp(
            prefix=".mixie-write-", dir=path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync_dir(path.parent)
        finally:
            Path(temporary).unlink(missing_ok=True)

    folders = sorted(
        path for path in root.iterdir()
        if path.name.startswith(".mixie-archived-")
    )

    for folder in folders:
        if folder.is_symlink() or not folder.is_dir():
            raise RuntimeError(f"Unsafe quarantine: {folder}")

    interrupted = [
        folder for folder in folders
        if (folder / "purge-state.json").exists()
        or (folder / "purge-state.json").is_symlink()
    ]

    if interrupted:
        selected = interrupted
        service.print("Interrupted purge found. Recovery verification required.")
    else:
        ready = service.verify_archived_purge_candidates()
        selected = [item["folder"] for item in ready]

    if not approved:
        service.print(f"Purge preview: {len(selected)} import(s)")
        service.print("Nothing deleted.")
        return selected

    completed = []

    for folder in selected:
        journal = folder / "recovery.json"
        state_path = folder / "purge-state.json"
        held = folder / "staging"
        resuming = state_path.exists()

        if (
            journal.is_symlink()
            or state_path.is_symlink()
            or held.is_symlink()
            or not journal.is_file()
        ):
            raise RuntimeError(f"Unsafe purge transaction: {folder}")

        allowed = {"recovery.json", "purge-state.json"}
        if held.exists():
            allowed.add("staging")

        if {p.name for p in folder.iterdir()} - allowed:
            raise RuntimeError("Unexpected files in purge transaction.")

        raw_journal = journal.read_bytes()
        journal_hash = hashlib.sha256(raw_journal).hexdigest()
        record = json.loads(raw_journal)
        provenance = sort.validate_cleanup_provenance(record)

        name = record.get("import_name")

        if (
            record.get("version") != 1
            or not isinstance(name, str)
            or name in ("", ".", "..")
            or Path(name).name != name
            or "/" in name or "\\" in name
            or not isinstance(record.get("staged_hashes"), dict)
            or not record["staged_hashes"]
        ):
            raise RuntimeError("Invalid purge recovery journal.")

        stage_path = Path(sort.staging_folder).resolve() / name

        if (
            record.get("original_staging_path") != str(stage_path)
            or stage_path.exists()
            or stage_path.is_symlink()
        ):
            raise RuntimeError(f"Live staging conflict: {name}")

        ledger_path = tag.script_folder / ".completed_reviews.json"

        if ledger_path.is_symlink() or not ledger_path.is_file():
            raise RuntimeError("Completion ledger unavailable.")

        ledger_hash = hashlib.sha256(
            ledger_path.read_bytes()
        ).hexdigest()

        if resuming:
            state = json.loads(state_path.read_text(encoding="utf-8"))

            if (
                state.get("version") != 1
                or state.get("journal_sha256") != journal_hash
                or state.get("ledger_sha256") != ledger_hash
            ):
                raise RuntimeError(
                    f"Purge recovery evidence changed: {name}"
                )
        else:
            if not held.is_dir():
                raise RuntimeError("Staged quarantine missing.")

            if sort.file_manifest(held) != record["staged_hashes"]:
                raise RuntimeError("Staged checksum mismatch.")

            state = {
                "version": 1,
                "journal_sha256": journal_hash,
                "ledger_sha256": ledger_hash
            }

            # Persist recovery instructions BEFORE removing any file.
            save_json(state_path, state)

        # Independently verify recoverability from the original ZIP.
        bulk = Path(record["original_archive"])
        source_name = record["archived_source"]

        if (
            bulk.is_symlink()
            or bulk.resolve() != backup / "OriginalDownloads-Bulk.zip"
            or not service._safe_component(source_name)
            or (provenance is None and source_name != f"{name}.zip")
        ):
            raise RuntimeError("Unsafe archived-original reference.")

        outer_manifest = sort.zip_manifest(bulk)

        if outer_manifest.get(source_name) != (
            record["archived_source_hash"]
        ):
            raise RuntimeError("Archived original checksum mismatch.")

        with zipfile.ZipFile(bulk) as archive:
            with tempfile.TemporaryFile() as temporary:
                with archive.open(source_name) as source:
                    shutil.copyfileobj(source, temporary)
                temporary.seek(0)
                original_files = sort.zip_manifest(temporary)

        expected = record["staged_hashes"]

        if original_files != expected:
            raise RuntimeError("Original archive is not recoverable.")

        # The finished library and its independent backup must agree.
        snapshot = Path(record["library_snapshot"])

        if (
            snapshot.is_symlink()
            or snapshot.resolve().parent != backup
            or not snapshot.name.startswith("MusicLibrary-")
            or snapshot.suffix.lower() != ".zip"
        ):
            raise RuntimeError("Unsafe library backup reference.")

        if sort.zip_manifest(snapshot) != sort.file_manifest(
            sort.music_library_folder
        ):
            raise RuntimeError("Finished library backup mismatch.")

        service._quarantine_completion_gate(record, service.load_completed_reviews())
        if held.exists():
            if not held.is_dir():
                raise RuntimeError("Invalid remaining staging files.")

            remaining = sort.file_manifest(held)

            if any(
                expected.get(relative) != digest
                for relative, digest in remaining.items()
            ):
                raise RuntimeError("Unexpected or changed staging file.")
        else:
            if not resuming:
                raise RuntimeError("Missing staging before purge.")
            remaining = {}

        # Only delete filenames present in the verified journal.
        for relative in sorted(remaining):
            target = held / relative

            if (
                target.is_symlink()
                or not target.is_file()
                or sort.file_checksum(target).hex()
                    != expected[relative]
            ):
                raise RuntimeError(f"Changed file: {relative}")

            target.unlink()

        if held.exists():
            for directory in sorted(
                (p for p in held.rglob("*") if p.is_dir()),
                key=lambda p: len(p.parts),
                reverse=True
            ):
                if directory.is_symlink():
                    raise RuntimeError("Unexpected directory symlink.")
                directory.rmdir()

            held.rmdir()

        sync_dir(folder)

        # Preserve an audit receipt outside the deleted quarantine.
        receipt_dir = backup / ".cleanup-purge-receipts"

        if receipt_dir.is_symlink():
            raise RuntimeError("Unsafe purge receipt directory.")

        receipt_dir.mkdir(exist_ok=True)

        receipt_path = receipt_dir / f"{journal_hash}.json"
        receipt = {
            "version": 1,
            "import_name": name,
            "original_journal": record,
            "purge_state": state
        }

        if receipt_path.exists():
            if receipt_path.is_symlink():
                raise RuntimeError("Unsafe existing purge receipt.")
            with receipt_path.open(encoding="utf-8") as stream:
                if json.load(stream) != receipt:
                    raise RuntimeError("Conflicting purge receipt.")
        else:
            save_json(receipt_path, receipt)


        # Atomically move the completed transaction into the
        # permanent evidence directory. Keep its small journals.
        # A crash before this rename leaves a resumable purge;
        # a crash afterward leaves a completed audit record.
        if held.exists() or held.is_symlink():
            raise RuntimeError(
                "Cannot finalize purge while staged files remain."
            )

        evidence = receipt_dir / f"{journal_hash}.evidence"

        if evidence.exists() or evidence.is_symlink():
            raise RuntimeError(
                f"Conflicting completed purge evidence: {evidence}"
            )

        folder.rename(evidence)
        sync_dir(root)
        sync_dir(receipt_dir)


        completed.append(name)
        service.print(f"PURGED: {name} ({len(expected)} files)")

    return completed


def verify_inbox_purge_candidates(service):
    """Audit both quarantined copies before permanent Inbox cleanup."""
    from collections import defaultdict
    import constants

    backup = (
        Path(sort.script_folder)
        / constants.backup_folder_name
    )
    root = backup / ".cleanup-quarantine"

    if root.is_symlink():
        raise RuntimeError("Unsafe quarantine root.")

    if not root.exists():
        service.print("No Inbox-backed quarantines.")
        return []

    if not root.is_dir():
        raise RuntimeError("Invalid quarantine root.")

    folders = sorted(
        p for p in root.iterdir()
        if p.name.startswith(".mixie-inbox-")
    )

    if not folders:
        service.print("No Inbox-backed quarantines.")
        return []

    library = Path(sort.music_library_folder).resolve()
    live = sort.file_manifest(library)

    # Require a current, verified backup of the entire library.
    snapshots = sorted(
        backup.glob("MusicLibrary-*.zip"),
        key=lambda p: p.stat().st_mtime,
        reverse=True
    )

    matching_snapshot = None
    for snapshot in snapshots:
        if snapshot.is_symlink() or not snapshot.is_file():
            continue
        if sort.zip_manifest(snapshot) == live:
            matching_snapshot = snapshot
            break

    if matching_snapshot is None:
        raise RuntimeError("No matching Music Library backup.")

    bulk = backup / "OriginalDownloads-Bulk.zip"
    if bulk.is_symlink() or not bulk.is_file():
        raise RuntimeError("Original download archive unavailable.")

    archived = sort.zip_manifest(bulk)
    ledger = service.load_completed_reviews()
    pending = {
        issue["import_name"] for issue in service.load_review_queue()
    }

    ready = []

    for folder in folders:
        if folder.is_symlink() or not folder.is_dir():
            raise RuntimeError("Unsafe quarantine folder.")

        if {p.name for p in folder.iterdir()} != {
            "recovery.json", "staging", "original"
        }:
            raise RuntimeError(
                f"Incomplete Inbox quarantine: {folder}"
            )

        journal = folder / "recovery.json"
        held_stage = folder / "staging"
        held_source = folder / "original"

        if any(p.is_symlink() for p in (
            journal, held_stage, held_source
        )):
            raise RuntimeError("Unsafe quarantine contents.")

        record = json.loads(journal.read_text(encoding="utf-8"))
        provenance = sort.validate_cleanup_provenance(record)

        name = record.get("import_name")
        source_name = record.get("source_name")

        def safe_name(value):
            return (
                isinstance(value, str)
                and value not in ("", ".", "..")
                and Path(value).name == value
                and "/" not in value
                and "\\" not in value
            )

        if (
            record.get("version") != 1
            or record.get("kind") != "inbox_cleanup"
            or not safe_name(name)
            or not safe_name(source_name)
            or type(record.get("source_is_dir")) is not bool
            or not isinstance(record.get("staged_hashes"), dict)
            or not isinstance(record.get("source_hashes"), dict)
            or not record["staged_hashes"]
        ):
            raise RuntimeError("Invalid Inbox recovery journal.")

        if name in pending:
            raise RuntimeError(f"Unresolved reviews: {name}")

        if (
            (Path(sort.staging_folder) / name).exists()
            or (Path(sort.inbox_folder) / source_name).exists()
        ):
            raise RuntimeError(f"Live import still exists: {name}")

        staged = sort.file_manifest(held_stage)
        if staged != record["staged_hashes"]:
            raise RuntimeError(f"Staged file mismatch: {name}")

        if record["source_is_dir"]:
            source_files = sort.file_manifest(held_source)
            prefix = source_name + "/"
            archived_source = {
                relative[len(prefix):]: digest
                for relative, digest in archived.items()
                if relative.startswith(prefix)
            }
        else:
            if not held_source.is_file():
                raise RuntimeError("Missing original download.")

            source_digest = sort.file_checksum(held_source).hex()

            if source_digest != record.get("source_sha256"):
                raise RuntimeError("Original download checksum mismatch.")

            if source_name.lower().endswith(".zip"):
                source_files = sort.zip_manifest(held_source)
            else:
                source_files = {source_name: source_digest}

            archived_source = source_files if (
                archived.get(source_name) == source_digest
            ) else {}

        if (
            source_files != record["source_hashes"]
            or archived_source != source_files
        ):
            raise RuntimeError(
                f"Original archive contents mismatch: {name}"
            )

        # V2 has already proved exact source coverage; original tags are not authority.
        provenance = service._quarantine_completion_gate(record, ledger)
        albums = defaultdict(list, service._completed_payload_groups(record, ledger))

        for relative in (() if albums else staged):
            if Path(relative).suffix.lower() not in (
                constants.music_file_types
            ):
                continue

            track = tag.read_track_metadata(
                held_stage / relative
            )
            if track is None:
                raise RuntimeError(f"Unreadable audio: {relative}")

            names = {
                value.strip()
                for value in track["album"]
                if value.strip()
            }
            if len(names) != 1:
                raise RuntimeError(
                    f"Ambiguous album metadata: {relative}"
                )

            key = " ".join(
                next(iter(names)).casefold().split()
            )
            albums[key].append(relative)

        if not albums:
            raise RuntimeError(f"No completed audio: {name}")

        for album_key, tracks in albums.items():
            entry = service._payload_completion_entry(ledger, name, tracks, staged, provenance)

            receipt = entry.get("receipt")

            if (
                not isinstance(receipt, dict)
                or len(receipt) < len(tracks)
            ):
                raise RuntimeError(
                    f"Incomplete album receipt: {album_key}"
                )

            for destination, digest in receipt.items():
                path = live_library_path(destination)
                if path.is_symlink() or not path.is_file():
                    raise RuntimeError(
                        f"Missing library file: {destination}"
                    )

                relative = path.resolve().relative_to(
                    library
                ).as_posix()

                if live.get(relative) != digest:
                    raise RuntimeError(
                        f"Library receipt mismatch: {relative}"
                    )

        ready.append({
            "name": name,
            "folder": folder,
            "albums": len(albums),
            "files": len(staged),
            "source_name": source_name
        })

        service.print(
            f"INBOX PURGE READY: {name} "
            f"({len(albums)} albums, {len(staged)} staged files)"
        )

    service.print(f"\nVerified Inbox purge candidates: {len(ready)}")
    service.print("VERIFICATION ONLY: Nothing deleted.")
    return ready


def purge_verified_inbox_quarantine(service, approved=False):
    """Purge verified Inbox/staging duplicates; resume interrupted purges."""
    import os
    import shutil
    import tempfile
    import zipfile
    import constants

    backup = Path(sort.script_folder) / constants.backup_folder_name
    root = backup / ".cleanup-quarantine"

    if backup.is_symlink() or root.is_symlink():
        raise RuntimeError("Unsafe backup or quarantine path.")

    if not root.exists():
        return []

    backup = backup.resolve()
    root = root.resolve()

    if not root.is_dir():
        raise RuntimeError("Invalid quarantine directory.")

    def sync_dir(path):
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save_json(path, value):
        fd, temporary = tempfile.mkstemp(
            prefix=".mixie-purge-", dir=path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync_dir(path.parent)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def safe_name(value):
        return (
            isinstance(value, str)
            and value not in ("", ".", "..")
            and Path(value).name == value
            and "/" not in value
            and "\\" not in value
        )

    folders = sorted(
        p for p in root.iterdir()
        if p.name.startswith(".mixie-inbox-")
    )

    seen_names = set()

    for folder in folders:
        if folder.is_symlink() or not folder.is_dir():
            raise RuntimeError(f"Unsafe quarantine: {folder}")

        journal = folder / "recovery.json"

        if journal.is_symlink() or not journal.is_file():
            raise RuntimeError(f"Missing cleanup journal: {folder}")

        record = json.loads(journal.read_text(encoding="utf-8"))
        name = record.get("import_name")

        if not safe_name(name) or name in seen_names:
            raise RuntimeError("Unsafe or duplicate cleanup identity.")

        seen_names.add(name)

    interrupted = [
        p for p in folders
        if (p / "purge-state.json").exists()
        or (p / "purge-state.json").is_symlink()
    ]

    if interrupted:
        selected = interrupted
        service.print("Interrupted Inbox purge detected.")
    else:
        ready = service.verify_inbox_purge_candidates()
        selected = [item["folder"] for item in ready]

    if not approved:
        service.print(f"Inbox purge preview: {len(selected)} import(s)")
        service.print("Nothing deleted.")
        return selected

    purged = []

    for folder in selected:
        if folder.parent != root:
            raise RuntimeError("Unsafe purge candidate path.")

        journal = folder / "recovery.json"
        state_path = folder / "purge-state.json"
        held_stage = folder / "staging"
        held_source = folder / "original"

        if any(p.is_symlink() for p in (
            journal, state_path, held_stage, held_source
        )):
            raise RuntimeError("Unsafe purge transaction.")

        raw = journal.read_bytes()
        journal_hash = hashlib.sha256(raw).hexdigest()
        record = json.loads(raw)
        provenance = sort.validate_cleanup_provenance(record)

        name = record.get("import_name")
        source_name = record.get("source_name")
        source_is_dir = record.get("source_is_dir")

        expected_stage = record.get("staged_hashes")
        expected_source = record.get("source_hashes")

        if (
            record.get("version") != 1
            or record.get("kind") != "inbox_cleanup"
            or not safe_name(name)
            or not safe_name(source_name)
            or type(source_is_dir) is not bool
            or not isinstance(expected_stage, dict)
            or not isinstance(expected_source, dict)
            or not expected_stage
            or expected_stage != expected_source
        ):
            raise RuntimeError(f"Invalid purge evidence: {folder}")

        # Both copies must represent exactly the same downloaded files.
        live_stage = Path(sort.staging_folder) / name
        live_source = Path(sort.inbox_folder) / source_name

        if any(
            p.exists() or p.is_symlink()
            for p in (live_stage, live_source)
        ):
            raise RuntimeError(f"Live import conflict: {name}")

        ledger_path = tag.script_folder / ".completed_reviews.json"

        if ledger_path.is_symlink() or not ledger_path.is_file():
            raise RuntimeError("Completion ledger unavailable.")

        ledger_hash = hashlib.sha256(
            ledger_path.read_bytes()
        ).hexdigest()

        resuming = state_path.exists()

        if resuming:
            state = json.loads(
                state_path.read_text(encoding="utf-8")
            )

            if (
                state.get("version") != 1
                or state.get("journal_sha256") != journal_hash
                or state.get("ledger_sha256") != ledger_hash
            ):
                raise RuntimeError(
                    f"Interrupted purge evidence changed: {name}"
                )
        else:
            state = None

        # Verify the archived original independently of quarantined files.
        bulk = backup / "OriginalDownloads-Bulk.zip"

        if bulk.is_symlink() or not bulk.is_file():
            raise RuntimeError("Original download archive missing.")

        bulk_hash = sort.file_checksum(bulk).hex()
        archived = sort.zip_manifest(bulk)

        if source_is_dir:
            prefix = source_name + "/"

            archived_source = {
                key[len(prefix):]: digest
                for key, digest in archived.items()
                if key.startswith(prefix)
            }

            if archived_source != expected_source:
                raise RuntimeError(
                    f"Original folder backup mismatch: {name}"
                )
        else:
            source_hash = record.get("source_sha256")

            if archived.get(source_name) != source_hash:
                raise RuntimeError(
                    f"Original download backup mismatch: {name}"
                )

            if source_name.lower().endswith(".zip"):
                with zipfile.ZipFile(bulk) as outer:
                    with tempfile.TemporaryFile() as temporary:
                        with outer.open(source_name) as stream:
                            shutil.copyfileobj(stream, temporary)
                        temporary.seek(0)

                        if sort.zip_manifest(temporary) != expected_source:
                            raise RuntimeError(
                                f"Original ZIP contents mismatch: {name}"
                            )
            elif expected_source != {source_name: source_hash}:
                raise RuntimeError(
                    f"Loose original file mismatch: {name}"
                )

        # Require an exact backup of the finished Music Library.
        library_files = sort.file_manifest(
            sort.music_library_folder
        )

        if resuming:
            if not isinstance(state, dict):
                raise RuntimeError("Invalid saved purge state.")
            snapshot = Path(state["library_snapshot"])

            if (
                snapshot.is_symlink()
                or snapshot.parent != backup
                or not snapshot.name.startswith("MusicLibrary-")
                or snapshot.suffix.lower() != ".zip"
                or not snapshot.is_file()
            ):
                raise RuntimeError("Unsafe saved library snapshot.")

            if sort.zip_manifest(snapshot) != library_files:
                raise RuntimeError("Library backup changed.")

            if (
                state.get("bulk_sha256") != bulk_hash
                or state.get("snapshot_sha256")
                    != sort.file_checksum(snapshot).hex()
            ):
                raise RuntimeError(
                    "Backup evidence changed during purge."
                )
        else:
            snapshot = None

            for candidate in sorted(
                backup.glob("MusicLibrary-*.zip")
            ):
                if candidate.is_symlink() or not candidate.is_file():
                    continue

                if sort.zip_manifest(candidate) == library_files:
                    snapshot = candidate
                    break

            if snapshot is None:
                raise RuntimeError(
                    "No verified Music Library snapshot."
                )

        def remaining_files(path, expected, must_be_dir):
            if not path.exists():
                if not resuming:
                    raise RuntimeError(
                        f"Missing copy before purge: {path}"
                    )
                return {}

            if path.is_symlink():
                raise RuntimeError(f"Unsafe symlink: {path}")

            if must_be_dir:
                if not path.is_dir():
                    raise RuntimeError(f"Expected directory: {path}")
                current = sort.file_manifest(path)
            else:
                if not path.is_file():
                    raise RuntimeError(f"Expected file: {path}")
                current = {
                    source_name: sort.file_checksum(path).hex()
                }

            if any(
                expected.get(relative) != digest
                for relative, digest in current.items()
            ):
                raise RuntimeError(
                    f"Unrecognized or changed file: {path}"
                )

            if not resuming and current != expected:
                raise RuntimeError(f"Incomplete original copy: {path}")

            return current

        service._quarantine_completion_gate(record, service.load_completed_reviews())
        staged_files = remaining_files(
            held_stage, expected_stage, True
        )
        original_files = remaining_files(
            held_source,
            expected_source if source_is_dir else {
                source_name: record.get("source_sha256")
            },
            source_is_dir
        )

        if not resuming:
            # This state must be durable before the first deletion.
            state = {
                "version": 1,
                "journal_sha256": journal_hash,
                "ledger_sha256": ledger_hash,
                "bulk_sha256": bulk_hash,
                "snapshot_sha256":
                    sort.file_checksum(snapshot).hex(),
                "library_snapshot": str(snapshot)
            }

        receipt_dir = backup / ".cleanup-purge-receipts"

        if receipt_dir.is_symlink():
            raise RuntimeError("Unsafe receipt directory.")

        receipt_dir.mkdir(exist_ok=True)

        evidence = receipt_dir / f"{journal_hash}.evidence"
        receipt_path = receipt_dir / f"{journal_hash}.json"

        if evidence.exists() or evidence.is_symlink():
            raise RuntimeError("Conflicting completed purge evidence.")

        receipt = {
            "version": 1,
            "import_name": name,
            "original_journal": record,
            "purge_state": state
        }

        if receipt_path.exists() or receipt_path.is_symlink():
            if receipt_path.is_symlink():
                raise RuntimeError("Unsafe purge receipt.")

            if json.loads(
                receipt_path.read_text(encoding="utf-8")
            ) != receipt:
                raise RuntimeError("Conflicting purge receipt.")

        if not resuming:
            save_json(state_path, state)

        def remove_tree(path, expected):
            if not path.exists():
                return

            actual = sort.file_manifest(path)

            if any(
                expected.get(relative) != digest
                for relative, digest in actual.items()
            ):
                raise RuntimeError("Unexpected file during deletion.")

            for relative in sorted(actual):
                target = path / relative

                if (
                    target.is_symlink()
                    or not target.is_file()
                    or sort.file_checksum(target).hex()
                        != expected[relative]
                ):
                    raise RuntimeError(
                        f"Changed file during purge: {relative}"
                    )

                target.unlink()

            directories = sorted(
                (p for p in path.rglob("*") if p.is_dir()),
                key=lambda p: len(p.parts),
                reverse=True
            )

            for directory in directories:
                if directory.is_symlink():
                    raise RuntimeError("Unsafe directory symlink.")
                directory.rmdir()

            path.rmdir()
            sync_dir(path.parent)

        # Delete only verified quarantine copies, never live music.
        remove_tree(held_stage, expected_stage)

        if source_is_dir:
            remove_tree(held_source, expected_source)
        elif held_source.exists():
            if (
                held_source.is_symlink()
                or not held_source.is_file()
                or sort.file_checksum(held_source).hex()
                    != record["source_sha256"]
            ):
                raise RuntimeError("Original download changed.")

            held_source.unlink()
            sync_dir(folder)

        if any(
            p.exists() or p.is_symlink()
            for p in (held_stage, held_source)
        ):
            raise RuntimeError("Quarantine copies remain.")

        if not receipt_path.exists():
            save_json(receipt_path, receipt)

        # Atomic finalization retains journals for future audits.
        folder.rename(evidence)
        sync_dir(root)
        sync_dir(receipt_dir)

        purged.append(name)
        service.print(f"INBOX PURGED: {name}")

    return purged


def auto_purge_verified_quarantines(service, *, allow_source_cleanup=False):
    """Purge completed imports only when source cleanup was explicitly authorized."""
    if type(allow_source_cleanup) is not bool:
        raise ValueError('Source cleanup authorization must be an explicit boolean.')
    purged = service.CleanupResults()
    if not allow_source_cleanup:
        return purged

    for label, operation in (
        ("Archive-backed", service.purge_verified_archived_quarantine),
        ("Inbox-backed", service.purge_verified_inbox_quarantine),
    ):
        try:
            results = operation(approved=True)
            purged.extend(results)

            if results:
                service.print(
                    f"{label} housekeeping complete: "
                    f"{len(results)} import(s)."
                )

        except Exception as error:
            purged.errors.append(str(error))
            service.print(
                f"{label} permanent cleanup deferred: {error}"
            )
            service.print(
                "Unverified files and recovery records "
                "have not been approved for removal."
            )

    return purged


def finish_prior_cleanup_before_ingest(service, *, allow_source_cleanup=False):
    """Resolve old quarantine BEFORE changing the bulk or library backups.

    This keeps restart journals compatible with the original immutable
    completion ledger and archive hashes needed for safe recovery.
    """
    if service._import_first_enabled():
        import mixie_finalizer
        mixie_finalizer.resume_cleanup(allow_source_cleanup=allow_source_cleanup)
        if mixie_finalizer._state()['active'] is not None:
            raise RuntimeError('Protected finalization recovery is pending; source cleanup requires explicit authorization.')
    backup = Path(sort.script_folder) / constants.backup_folder_name
    if backup.is_symlink():
        raise RuntimeError("Backup directory is a symbolic link.")
    root = backup / ".cleanup-quarantine"
    if root.is_symlink():
        raise RuntimeError("Quarantine root is a symbolic link.")
    if not root.exists():
        return
    if not root.is_dir():
        raise RuntimeError("Invalid quarantine root.")
    def outstanding():
        return sorted(
            p for p in root.iterdir()
            if p.name.startswith((".mixie-inbox-", ".mixie-archived-"))
        )
    resumed = service.CleanupResults()
    if outstanding():
        service.print("Finishing previous verified cleanup before new imports...")
        resumed = service.auto_purge_verified_quarantines(allow_source_cleanup=allow_source_cleanup)
    if outstanding():
        raise RuntimeError(
            "Unfinished cleanup recovery remains; original evidence must "
            "be reconciled before starting another Ingest."
        )
    return resumed
