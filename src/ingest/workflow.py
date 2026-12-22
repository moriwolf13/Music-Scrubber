"""Run a single ingest pass, from Inbox discovery to final backup and review."""
from copy import deepcopy
from itertools import chain
from pathlib import Path
import archive
import lookup
import mixie_recording_tags as recording_tags
import mixie_terminal as terminal
import os
import review
import sort
import sys
import tag
import zipfile


def _waiting(issue):
    return (issue.get('details') or {}).get('kind') == 'provider_unavailable'


def _same_sources(issue, other):
    return (issue['import_name'] == other['import_name']
            and set(issue['tracks']) == set(other['tracks']))


def _check_retry(service, issue, album):
    """Do not replay a lookup against replacement files or over someone's edits."""
    if any(service._pending_retry_has_user_choices(row) for row in service.load_review_queue()
           if _same_sources(issue, row)):
        raise ValueError('Online retry skipped because saved review choices changed.')
    current = service._album_issue(album)
    if (not _same_sources(issue, current) or not issue.get('source_fingerprint')
            or service.review_fingerprint(current) != issue['source_fingerprint']):
        raise ValueError('Online retry skipped because the staged files changed.')


def run(service, selection=None, *, allow_source_cleanup=False, discoveries=None):
    args = [argument for argument in sys.argv[1:] if argument != '--allow-source-cleanup']
    args = [] if discoveries is not None or args in (['--auto-ingest'], ['--review-pending']) else args
    already_verified = error_count = recorded_count = 0
    inbox_problems = []
    recorded_keys = set()
    previous_keys = set()
    cleaned, purged, latest_purged = [], [], []
    preflight_key = None
    target = None
    test_copies = "--test-copy" in args
    commit = "--commit" in args
    auto_ingest = False
    explicitly_authorized_cleanup = allow_source_cleanup

    # Open the interactive menu when no arguments are supplied
    if not args:
        choice = selection if selection is not None else service._main_choice()

        if choice == "1":
            auto_ingest = True
            # The finalizer checks both whole deliveries and independent album folders.
            allow_source_cleanup = True
            service.print("\nAutomatically ingesting verified music...")
            service.print("  Archive-backed cleanup enabled for verified album folders and deliveries.")
            try:
                preflight_key = service.get_acoustid_client_key()
                if not preflight_key:
                    # Historical explicit --allow-source-cleanup can still recover
                    # a previously journaled transaction without an online key.
                    # Merely choosing Auto-Ingest never starts cleanup in this case.
                    if not explicitly_authorized_cleanup:
                        raise ValueError("AcoustID client key is not configured; staging, identification and automatic cleanup were not started.")
                import mixie_finalizer
                initial_archive = service._prepare_artist_archives()
                if discoveries is None:
                    with mixie_finalizer.observed_archives() as prior_proofs:
                        resumed = service.finish_prior_cleanup_before_ingest(allow_source_cleanup=allow_source_cleanup) or []
                    cleaned.extend(prior_proofs['quarantined'])
                    purged.extend(prior_proofs['purged'])
                    purged.extend(resumed)
                    error_count += len(getattr(resumed, "errors", []))
                elif service._import_first_enabled() and mixie_finalizer._state()['active'] is not None:
                    raise ValueError("Finish the previous verified cleanup before importing device music.")
                if not preflight_key:
                    raise ValueError("AcoustID client key is not configured; staging and identification were not started.")
                import reviewing.session as mixie_review_session
                if discoveries is None:
                    mixie_review_session.current_choices(service)
                with terminal.compact_operation("Checking and staging Inbox", root=tag.script_folder):
                    staged = (sort.stage_for_ingest(organize=service._import_first_enabled())
                              if discoveries is None else sort.stage_sync_batch(discoveries))
                    inbox_problems = list(getattr(staged, 'deferred', ()))
            except Exception as error:
                service.print(f"Ingest stopped before staging: {error}")
                terminal.mixie_events.emit('run_summary', newly_archived=0, previously_imported=0,
                    library_only=0, needs_review=0, errors=error_count + 1, archive_or_staging_error=str(error))
                service._ingest_report(errors=error_count + 1, purged=purged)
                return
        elif choice == "2":
            service.print("\nAuditing Music Library...")
            tag.main(tag.library_folder)
            return
        elif choice == "3":
            from sync.cli import menu
            menu(service)
            return
        elif choice == "4":
            try:
                pending = service.load_review_queue()
                current = service._retire_absent_review_issues(pending)
                if len(current) != len(pending):
                    service.save_review_queue(current)
                service.review_manager_menu(current)
            except (OSError, ValueError) as error:
                service.print(f"\nCannot load review queue: {error}")
            return
        elif choice == "5" and service._import_first_enabled():
            try:
                service._backup_library()
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as error:
                service.print(f'Library backup incomplete: {error}')
            return
        elif choice == "0":
            service.print("\nGoodbye!")
            return

        else:
            service.print("\nInvalid option.")
            return

    elif args[:1] == ['--check-pending'] and len(args) > 1:
        if any(name.startswith('--') or not name.strip() for name in args[1:]):
            raise ValueError("Supply exact pending album names after --check-pending.")
        return service.retry_pending_albums(preview_only=True, allow_source_cleanup=allow_source_cleanup,
                                    album_names=args[1:])

    elif args in (['--retry-pending'], ['--check-pending']):
        if args == ['--check-pending'] and allow_source_cleanup:
            raise ValueError("A pending-album dry check cannot authorize source cleanup.")
        return service.retry_pending_albums(preview_only=(args == ['--check-pending']),
                                    allow_source_cleanup=allow_source_cleanup)

    elif args == ['--finalize-verified']:
        return service.finalize_verified_imports(allow_source_cleanup=allow_source_cleanup)

    # Preserve our existing command-line testing options
    elif "--stage-only" in args:
        sort.stage_for_ingest(organize=service._import_first_enabled())
        return
    else:
        target = next(
            (arg.casefold() for arg in args if not arg.startswith("--")),
            None
        )

    # Identify and preview staged albums using the already validated session key.
    api_key = preflight_key if auto_ingest else service.get_acoustid_client_key()
    if not api_key:
        service.print("AcoustID client key is not configured.")
        return
    albums = tag.group_staged_albums()
    if discoveries is not None:
        albums = {k: v for k, v in albums.items() if k[0] in staged.live_sources}
    if auto_ingest:
        prior = service.load_review_queue()
        current = service._retire_absent_review_issues(prior) if discoveries is None else prior
        if len(current) != len(prior):
            service.save_review_queue(current)
        # A saved human decision owns its original set of tracks. Keep that
        # group intact if a new split would divide it before explicit Apply.
        protected = {(i.get('import_name'), frozenset(i.get('tracks', ())))
                     for i in current if service._pending_retry_has_user_choices(i)}
        for key, core in list(albums.items()):
            if not core.get('split_core'):
                continue
            extra_key = (key[0], ('extras', key[1]))
            tracks = core['tracks'] + albums[extra_key]['tracks']
            paths = frozenset(str(Path(row['path']).relative_to(tag.staging_folder)) for row in tracks)
            if (key[0], paths) in protected:
                albums[key] = {**core, 'tracks': tracks, 'split_core': False}
                del albums[extra_key]
    if auto_ingest and discoveries is None and service._import_first_enabled():
        import ingest.ownership as ownership
        if ownership.fold_staged(albums,current):
            albums=tag.group_staged_albums()
    if auto_ingest:
        # Refresh only receipts for albums actually present. Old/changed source
        # and output claims are saved to immutable history, never silently
        # treated as a new Manual Review requirement or cleanup authorization.
        service._refresh_staged_import_receipts(albums)
    # A stage-level duplicate index is built BEFORE any online identification.
    # Stream identity is mandatory; album names are only a cheap candidate filter.
    duplicate_index = None
    if auto_ingest and service._import_first_enabled() and len(albums) > 1:
        import ingest.duplicates as mixie_batch_duplicates
        duplicate_index = mixie_batch_duplicates.BatchDuplicates(albums)
        if duplicate_index.representative:
            service.print(f"  Early duplicate detection: {len(duplicate_index.representative)} "
                  "matching album delivery(s); online scans will be reused.")
    # Keep exact duplicate deliveries next to their owner so a verified scan is
    # reused immediately rather than scanning unrelated albums first.
    ordered_albums = (mixie_batch_duplicates.ordered_deliveries(albums, duplicate_index)
                      if duplicate_index is not None else list(albums.items()))
    if auto_ingest and service._import_first_enabled():
        from ingest.ownership import single
        ordered_albums.sort(key=lambda pair: single(albums[duplicate_index.source(pair[0]) or pair[0]]
                                                    if duplicate_index else pair[1]))
    unique_count = len(albums) - (len(duplicate_index.representative) if duplicate_index else 0)
    if auto_ingest:
        terminal.mixie_events.emit('run_workload', total=unique_count)
    if auto_ingest and duplicate_index is not None:
        service.print(terminal.color(f'  Workload: {unique_count} unique album scans; '
                             f'{len(duplicate_index.representative)} exact-audio duplicate deliveries.', 'gold'))
    if commit:
        matches = [
            album for album in albums.values()
            if target and album["album"].casefold() == target
        ]

        if len(matches) != 1:
            service.print("Commit requires exactly one named staged album.")
            return

    if not albums:
        service.print("No staged albums found.")
        if discoveries is not None:
            service._ingest_report(errors=error_count, inbox_problems=inbox_problems)
            return
        if auto_ingest:
            service.print("Checking previously verified cleanup transactions...")
            resumed = service.auto_purge_verified_quarantines(allow_source_cleanup=allow_source_cleanup)
            purged.extend(resumed)
            errors = error_count + len(getattr(resumed, "errors", []))
            summary = {}
            if initial_archive:
                service._print_archive_layout(initial_archive)
                summary['artist_zips'] = initial_archive['visible_zips']
            terminal.mixie_events.emit('run_summary', newly_archived=0, previously_imported=0,
                library_only=0, needs_review=0, errors=errors, inbox_deferred=inbox_problems, **summary)
            service._ingest_report(errors=errors, purged=purged, inbox_problems=inbox_problems)
        return

    completed = {}
    review_queue = []
    interrupted = False
    pending_issues = (
        service.load_review_queue() if auto_ingest else []
    )
    completed_entries = (
        service.load_completed_reviews() if auto_ingest else {}
    )
    if auto_ingest and any(album.get('organized') for album in albums.values()):
        import ingest.fingerprints as mixie_fingerprint_copies
        import mixie_staging
        pinned_folders = mixie_staging._pinned_albums(mixie_staging.records(), pending_issues)
    else:
        pinned_folders = set()


    duplicate_owners = ({child[0]: owner[0] for child, owner in duplicate_index.representative.items()}
                        if duplicate_index is not None else {})
    # Before any import or archive/cleanup, protect previously saved human review
    # choices on an album that has just become a duplicate. Do not silently
    # discard or orphan those decisions when consolidating its review queue.
    if auto_ingest and duplicate_owners:
        for previous in pending_issues:
            if (previous.get('import_name') in duplicate_owners and
                    (any(previous.get(field) for field in
                         ('decisions', 'decision', 'manual_fields', 'artwork_decision',
                          'tag_edits', 'interpretation')) or
                     previous.get('review_status') == 'reviewed')):
                service.print('Duplicate has existing saved review choices. Consolidate those'
                      ' choices in Manual Review before this batch can be finalized.')
                return
    rescanned = set()
    unique_index = 0
    # Only the first pass can add work. Keep the original album object and
    # its revision-checked audio cache until the end of this run.
    retries = {}
    retry_attempts = recovered = 0
    def retry_albums():
        for key in retries:
            yield key, albums[key]

    for album_index, (key, album) in enumerate(chain(ordered_albums, retry_albums())):
        inspection_cache = {}
        label = terminal.mixie_events.display_album(album)
        retrying = album_index >= len(ordered_albums)
        if retrying:
            pending, inspection_cache = retries[key]
            owner = None
            position = album_index - len(ordered_albums) + 1
            service.print(f"Retrying online verification {position}/{len(retries)} · {label}")
            terminal.mixie_events.emit('provider_retry', album_id=terminal.mixie_events.album_key(album),
                                       index=position, total=len(retries), album=label)
        elif auto_ingest:
            owner = duplicate_index.source(key) if duplicate_index else None
            if owner is None:
                unique_index += 1
                service.print(terminal.color(f"\nAlbum {unique_index}/{unique_count}", "header"))
            else:
                service.print(terminal.color(f"\n  DUPLICATE DELIVERY  ·  {label}", "gold"))
                service.print("  Verified identical audio samples; no second online scan or duplicate review.")
        if target and album["album"].casefold() != target:
            continue
        if auto_ingest and not (Path(tag.staging_folder) / key[0]).is_dir():
            # An already finalized delivery may have disappeared during this
            # batch's archive/cleanup. Ignore a stale in-memory album snapshot;
            # never regenerate a review item for physically absent source data.
            service.print('  Source no longer staged; skipping outdated album snapshot.')
            continue
        if auto_ingest and owner is not None:
            # Do not create a second receipt or review for identical audio.
            # Full provenance/source checks still occur before any cleanup.
            duplicate_index.validated_mapping(key)
            service.print('  Grouped with first delivery; only the best representative is scanned.')
            continue

        evidence_fingerprint = None
        scanning = False
        if auto_ingest:
            if terminal.mixie_events.enabled():
                album['_event_album_id'] = terminal.mixie_events.album_key(album)
            terminal.publish_album_snapshot(album)
        try:
            if retrying:
                _check_retry(service, pending, album)
                # The previous diagnostic stays in the on-disk checkpoint until
                # a new result replaces it or a verified receipt supersedes it.
                review_queue.remove(pending)
                for entry in inspection_cache.values():
                    entry['retry_missing'] = True
                album['_fingerprint_cache'] = inspection_cache
            if auto_ingest:
                source_issue = {
                    "import_name": key[0],
                    "tracks": [
                        str(
                            Path(track["path"]).resolve()
                            .relative_to(tag.staging_folder.resolve())
                        )
                        for track in album["tracks"]
                    ]
                }

                if ((service._import_first_enabled() and (
                            service.is_staged_album_already_imported(source_issue)
                            or service.is_library_import_verified(source_issue)))
                        or service.is_review_complete(source_issue, completed_entries)):
                    service.print(
                        f"Previously imported; identification skipped: "
                        f"{label} (archive status checked at finalization)"
                    )
                    terminal.publish_album_snapshot(album)
                    terminal.publish_album_result(album, 'already_imported',
                                                  reason='Archive status checked during finalization')
                    # A currently validated existing import is not unresolved
                    # metadata work, even if its older queue row says so.
                    rescanned.add((source_issue['import_name'], tuple(sorted(source_issue['tracks']))))
                    previous_keys.add(key)
                    already_verified += 1
                    continue

            if auto_ingest:
                matched_pending = [entry for entry in pending_issues
                    if entry.get("import_name") == key[0]
                    and set(entry.get("tracks", ())) == set(service._album_issue(album)["tracks"])]
                if len(matched_pending) == 1:
                    saved_issue = matched_pending[0]
                    _current, valid = service._invalidate_stale_choices(saved_issue)
                    saved_interpretation = saved_issue.get("interpretation") or {}
                    has_approval = (saved_issue.get("review_status") == "reviewed"
                        or (saved_interpretation.get("status") == "pending_application"
                            and saved_interpretation.get("user_approved") is True))
                    if valid and has_approval:
                        # Older advanced approvals also belong in the Apply list.
                        saved_issue["review_status"] = "reviewed"
                        service.print(f"Saved review awaiting explicit Apply: {label}")
                        terminal.publish_album_result(album, "awaiting_apply", reason="Approval saved in Review")
                        review_queue.append(deepcopy(saved_issue))
                        continue
            if auto_ingest and not retrying and album.get('organized'):
                prior_issue = service._album_issue(album)
                cache = mixie_fingerprint_copies.prepare(
                    album, pinned_folders, [i for i in service.load_review_queue() if i.get('import_name') == key[0]])
                if cache:
                    album['_fingerprint_cache'] = cache
                if len(album['tracks']) != len(prior_issue['tracks']):
                    rescanned.add((key[0], tuple(sorted(prior_issue['tracks']))))
                    terminal.publish_album_snapshot(album)
                    if album.get('_grouped_review_edits'):
                        retained, = [entry for entry in service.load_review_queue() if entry.get('import_name') == key[0]
                                     and set(entry['tracks']) == set(service._album_issue(album)['tracks'])]
                        reason = 'Duplicate copies grouped. Your saved tag edits are ready to review and apply.'
                        retained['reason'] = reason
                        review_queue.append(retained)
                        terminal.publish_album_result(album, 'needs_review', reason=reason)
                        continue
            if auto_ingest and not retrying and service._import_first_enabled() and not matched_pending:
                import ingest.ownership as ownership
                owned=ownership.owned_receipt(service,album)
                if owned is not None:
                    issue=service._album_issue(album)
                    service.record_library_only_import(issue,owned)
                    completed[key]=owned
                    recorded_keys.add(key)
                    recorded_count += 1
                    rescanned.add((key[0],tuple(sorted(issue['tracks']))))
                    terminal.publish_album_result(album,'already_imported',reason='Recording verified in its album')
                    service.print(f"Album copy verified. Archiving standalone delivery: {label}")
                    continue
            # Bind diagnostics to the payload present BEFORE provider work.
            # A later error cannot authorize evidence for changed source bytes.
            evidence_fingerprint = service.review_fingerprint(service._album_issue(album))
            if retrying and evidence_fingerprint != pending['source_fingerprint']:
                raise ValueError('Staged files changed before the provider retry.')
            # Automatic rechecks never replay human choices. Reconciliation keeps
            # unapproved drafts on failure; approved work is applied only by Review.
            if auto_ingest:
                inspection_cache = album.setdefault('_fingerprint_cache', {})
            if retrying:
                retry_attempts += 1
            with recording_tags.single_search_session():
                scanning = True
                plan = service.preview_album(album, api_key, reviewed_decision=None, artwork_decision=None,
                                             manual_fields=None, interpretation=None, auto_mode=auto_ingest)
                scanning = False
                if auto_ingest:
                    label = terminal.mixie_events.display_album(album, (plan.get('_batch_common') or {}).get('album'))
                    with terminal.compact_operation(f"Verifying and importing {label}", root=tag.script_folder):
                        receipt = service.test_album_plan(
                            plan, album, commit=True, auto=True,
                            same_batch_receipts=tuple(completed.values()),
                        )
                elif test_copies or commit:
                    service.test_album_plan(plan, album, commit=commit, auto=False)

            if auto_ingest:
                if receipt:
                    # Only VERIFIED successful imports supersede a prior review
                    # without a fresh failure diagnostic. A scan mock/no-op or
                    # interrupted commit must leave human drafts recoverable.
                    current_issue = service._album_issue(album)
                    rescanned.add((current_issue['import_name'], tuple(sorted(current_issue['tracks']))))
                    if service._import_first_enabled():
                        # Important ordering: prove the library first. ZIP creation
                        # never controls whether this import is successful.
                        service.record_library_only_import(service._album_issue(album), receipt)
                        if album.get('organized'):
                            pinned_folders.add(key[0])
                        recorded_count += 1
                        recorded_keys.add(key)
                    terminal.show_confirmed_changes(plan.get("_verified_changes", []),
                                                    album=label,
                                                    artist=(plan.get('_batch_common') or {}).get('album_artist'))
                    completed[key] = receipt
                    if retrying:
                        recovered += 1
                        service.print(f"Online verification recovered: {label}")
                    terminal.publish_album_result(album, 'library_verified',
                                                  reason='Archive verification follows')
                elif retrying:
                    review_queue.append(pending)
                    terminal.publish_album_result(album, 'provider_unavailable', reason='Retry produced no verified import.')

        except (Exception, KeyboardInterrupt) as error:
            if auto_ingest and album.get('organized') and os.path.lexists(
                    mixie_staging._location().with_name('album-replacement.json')):
                service.print("Album regrouping was interrupted. Run Ingest Music again to resume it.")
                return
            interrupted = isinstance(error, KeyboardInterrupt)
            details = {"kind": "interrupted"} if interrupted else {}

            if isinstance(error, (review.AlbumReviewRequired, review.LibraryFileConflict, service.ProviderUnavailable)):
                details = error.details
            elif isinstance(error, tag.MetadataConflictError):
                details = {
                    "kind": "metadata_conflict",
                    "field": error.field,
                    "existing_values": error.existing,
                    "reference_value": error.expected,
                    "track": Path(error.path).name,
                    "path": error.path
                }
                if getattr(error, "release_numbering", None):
                    # Keep the full candidate audit; the verified selection is
                    # source-bound numbering evidence, not identity approval.
                    snapshot = error.release_audit
                    details["tracks"] = snapshot["tracks"]
                    details["releases"] = snapshot["releases"]
                    details["verified_release_numbering"] = error.release_numbering

            elif isinstance(error, service.ArtworkReviewRequired):
                details = {
                    "kind": "artwork_conflict",
                    "candidates": error.candidates,
                    "release_ids": error.release_ids
                }
            elif isinstance(error, tag.RequiredMetadataReview):
                details = {
                    "kind": "required_metadata",
                    "fields": error.fields
                }
            elif scanning and not interrupted:
                provider_error = lookup.provider_error_evidence("musicbrainz", error)
                if provider_error["retryable"]:
                    details = {"kind": "provider_unavailable", "retryable": True,
                               "provider_errors": [provider_error]}
            if not interrupted and not isinstance(error, (ValueError, service.ArtworkReviewRequired)) and details.get("kind") != "provider_unavailable":
                error_count += 1

            details = deepcopy(details)
            stable = False
            if evidence_fingerprint is not None:
                try:
                    stable = service.review_fingerprint(service._album_issue(album)) == evidence_fingerprint
                except (OSError, ValueError, RuntimeError):
                    pass
            if stable:
                # An existing pin (including None) belongs to the original
                # evidence; a failed retry cannot promote it to a new payload.
                details.setdefault('source_fingerprint', evidence_fingerprint)
            else:
                details['source_fingerprint'] = None
            issue = {
                "import_name": key[0],
                "details": details,
                "album": album["album"],
                "status": "provider_unavailable" if details.get("kind") == "provider_unavailable" else "needs_review",
                "error_type": type(error).__name__,
                "reason": "User interrupted; retry later." if interrupted else str(error),
                "tracks": [
                    str(Path(track["path"]).relative_to(
                        tag.staging_folder
                    ))
                    for track in album["tracks"]
                ],
                **({'source_fingerprint': details['source_fingerprint']}
                   if details.get('source_fingerprint') else {})
            }
            if retrying and pending in review_queue:
                review_queue.remove(pending)
            review_queue.append(issue)
            # An exception during publication might follow a write. Only
            # retry provider failures during the read-only planning phase.
            deferred = (auto_ingest and scanning and not retrying and _waiting(issue)
                        and details.get('retryable') is True and stable
                        and details.get('source_fingerprint') == evidence_fingerprint
                        and not any(service._pending_retry_has_user_choices(row) for row in matched_pending))
            if deferred:
                retries[key] = issue, inspection_cache
            title = 'Awaiting provider' if _waiting(issue) else 'Needs review'
            service.print(f"\n{title}: {label}")
            service.print(f"Reason: {issue['reason']}")
            if deferred:
                service.print("Will retry after the remaining albums.")
            elif not _waiting(issue):
                review.show_track_problems(getattr(error, "details", None))
            terminal.publish_album_result(album, 'provider_deferred' if deferred else issue['status'],
                                          reason=issue['reason'])
        # Checkpoint pending reviews before beginning the next album. The last
        # album is immediately followed by the existing batch-end atomic save.
        if auto_ingest and review_queue and (interrupted or album_index < len(ordered_albums) + len(retries) - 1):
            token = service._review_checkpoint.set(True)
            try:
                # Save pending recovery data without repetitive full archive checks.
                service.save_review_queue(service.reconcile_review_queue(review_queue, duplicate_owners=duplicate_owners)
                                  if duplicate_owners else service.reconcile_review_queue(review_queue))
            finally:
                service._review_checkpoint.reset(token)
        if interrupted:
            service.print("Ingestion interrupted. Completed review decisions remain saved.")
            break

    if retries:
        service.print(f"Provider retries: {retry_attempts} attempted, {recovered} verified.")

    # The finalizer verifies the live library against its album ZIP before cleanup.
    if auto_ingest and service._import_first_enabled():
        import mixie_finalizer
        def _archive_progress(message):
            # compact_operation redirects stdout into the diagnostic log; keep
            # small live progress notices on stderr so large archives never
            # appear silently frozen. Strip terminal control characters.
            sys.stderr.write('  ' + terminal._safe(message) + '\n')
            sys.stderr.flush()

        terminal.mixie_events.emit('backup_start', album='', review=False)
        import mixie_progress
        with mixie_progress.task(scope='Archive & cleanup'), mixie_finalizer.observed_archives() as proofs, terminal.compact_operation(
                'Archiving and finalizing verified albums', root=tag.script_folder):
            archived_count, finalization_errors = mixie_finalizer.finish_verified_albums(
                service, albums, duplicate_index,
                allow_source_cleanup=allow_source_cleanup, progress=_archive_progress, selected_only=True)
        retention_suffix = mixie_finalizer.SHARED_UNRESOLVED
        if proofs.get('loose_pins'):
            from ingest import loose_cleanup
            loose_cleanup.rebind(service, review_queue, proofs['loose_pins'])
        cleaned.extend(proofs['quarantined'])
        purged.extend(proofs['purged'])
        retained_sources = {n.removesuffix(retention_suffix).removesuffix(': ') for n in finalization_errors
                            if n.endswith(retention_suffix)}
        awaiting_cleanup = len((set(cleaned)-set(purged)) | retained_sources)
        error_count += sum(not notice.endswith(retention_suffix) for notice in finalization_errors)
        for notice in finalization_errors:
            service.print(f'  Archive/cleanup deferred: {notice}')
        if archived_count:
            service.print(f'  Verified and archived {archived_count} album group(s).')
        if proofs.get('album_folders'):
            service.print(f"  Cleared {len(proofs['album_folders'])} verified album folder(s) from shared downloads.")
        for snapshot in sorted(proofs.get('library_snapshots', ())):
            service.print('  Verified Music Library backup: ' + terminal._safe(snapshot))
        if not allow_source_cleanup:
            service.print('  Source cleanup was not authorized; Inbox and staging remain intact.')
        # If interrupted, keep unprocessed older reviews; otherwise replace
        # diagnostics for every album this run actually rescanned.
        review_queue = (service.reconcile_review_queue(review_queue, duplicate_owners=duplicate_owners,
                                               rescanned=rescanned)
                        if duplicate_owners else service.reconcile_review_queue(review_queue, rescanned=rescanned))
        # Finalization may have physically purged a completed delivery after
        # the album snapshot was collected. Such absent source diagnostics are
        # historical recovery evidence, NOT fresh Manual Review tasks.
        review_queue = service._retire_absent_review_issues(review_queue)
        review_path = service.save_review_queue(review_queue)
        if not interrupted and discoveries is None:
            import ingest.ownership as ownership
            copy_problems = ownership.consolidate_library(proofs['library_folders'])
            if copy_problems:
                finalization_errors = [*finalization_errors, *copy_problems]
                error_count += len(copy_problems)
                awaiting_cleanup += len(copy_problems)
        service.print(f"\nReview queue saved: {len(review_queue)} album(s)")
        service.print(f"Review file: {review_path}")
        archive_pending = sum(service._archive_pending(entry) for entry in review_queue)
        finalized_new = 0
        for key in recorded_keys | previous_keys:
            issued = service._album_issue(albums[key])
            archived = ((issued['import_name'], tuple(sorted(issued['tracks']))) in proofs['archived'] or
                        mixie_finalizer.is_album_finalized(service, issued))
            retained = next((n for n in finalization_errors if issued['import_name'] in getattr(n, 'album_names', ())
                             or n.startswith((issued['import_name'] + ':', albums[key]['album'] + ':'))), '')
            if archived:
                finalized_new += int(key in recorded_keys)
                final_state = 'cleanup_pending' if retained else ('completed' if key in recorded_keys else 'previously_archived')
                reason = retained or 'Tagged library files verified against their backup.'
            else:
                final_state = 'archive_pending'
                reason = retained or 'Verified library output awaits archive proof.'
            terminal.publish_album_result(albums[key],final_state,reason=reason)
        import mixie_archive_layout as layout
        archive_summary = {}
        try:
            visible = layout.visible_tree(archive.backup_folder, recovering=True)
            service._print_archive_layout(visible)
            layout._require_clean(Path(archive.backup_folder), visible)
            archive_summary['artist_zips'] = visible['visible_zips']
        except (ValueError, RuntimeError, OSError) as error:
            error_count += 1
            archive_summary['archive_or_staging_error'] = str(error)
            service.print(f'Archive layout needs attention: {error}')
        approved_count = sum(entry.get('review_status') == 'reviewed' and not service._archive_pending(entry)
                             for entry in review_queue)
        provider_waiting = sum(_waiting(entry) and entry.get('review_status') != 'reviewed'
                               and not service._archive_pending(entry) for entry in review_queue)
        pending_count = len(review_queue) - archive_pending - approved_count - provider_waiting
        terminal.mixie_events.emit('run_summary', newly_archived=archived_count,
            previously_imported=len(previous_keys), library_only=recorded_count-finalized_new,
            purged=len(set(purged)), quarantined=len(set(cleaned)), awaiting_cleanup=awaiting_cleanup,
            library_snapshots=sorted(proofs.get('library_snapshots', ())), cleanup_problems=list(finalization_errors), needs_review=pending_count,
            approved=approved_count, archive_pending=archive_pending, errors=error_count, inbox_deferred=inbox_problems,
            provider_waiting=provider_waiting, provider_retried=retry_attempts, provider_recovered=recovered,
            **archive_summary)
        service._ingest_report(archived_count, already_verified,
                       pending_count,
                       error_count, set(cleaned), set(purged), awaiting_cleanup=awaiting_cleanup,
                       verified_library=archive_pending,
                       inbox_problems=inbox_problems,
                       provider_waiting=provider_waiting)
        service.print(f'Needs your review: {pending_count} | Approved to apply: {approved_count} | Awaiting backup: {archive_pending}')
        service.print('Completed albums have a verified library backup. Only library albums are backed up.')
        if archive_pending:
            service.print(f'{archive_pending} import(s) await required album archive verification; no metadata reapproval needed.')
            service.print('Use Review Manager → Finish / Retry Required Archives, or --finalize-verified.')
        to_review = [entry for entry in review_queue
                     if entry.get('review_status') != 'reviewed' and not service._archive_pending(entry)
                     and not _waiting(entry)]
        if to_review and os.environ.get("MIXIE_GUI_REVIEW") != "1":
            service.print(f"\nMIXIE: {len(to_review)} album(s) genuinely need your attention.")
            try:
                choice = service.input('Would you like to review them now? (y/N): ').strip().casefold()
            except (KeyboardInterrupt, EOFError):
                choice = 'n'
            if choice in ('y', 'yes'):
                service.review_manager_menu(review_queue)
        return

    # Legacy archive-backed ingestion is retained for unmarked installations
    # and the existing isolated safety/cleanup regression tests.
    if auto_ingest:
        service.print("\nFinalizing ingestion archives...")

        try:
            if retries:
                review_queue = service.reconcile_review_queue(review_queue, rescanned=rescanned)
            else:
                review_queue = service.reconcile_review_queue(review_queue)
            review_path = service.save_review_queue(review_queue)
            service.print(
                f"\nReview queue saved: "
                f"{len(review_queue)} album(s)"
            )
            service.print(f"Review file: {review_path}")
            # Always preserve original downloads, even when every album needs
            # review. Only the empty *library* archive is optional.
            library_root = Path(sort.music_library_folder)
            review_only_empty_library = (
                not completed and not already_verified
                and not any(p.is_file() for p in library_root.rglob("*"))
            )
            with terminal.compact_operation("Verifying ingestion archives", root=tag.script_folder):
                if review_only_empty_library:
                    try:
                        originals_zip = archive.update_original_downloads_archive()
                    except ValueError as archive_error:
                        # The only benign empty archive case.
                        if str(archive_error) != "No downloads to archive.":
                            raise
                        originals_zip = None
                    library_zip = None
                else:
                    originals_zip = archive.update_original_downloads_archive()
                    library_zip = archive.create_verified_zip(
                        sort.music_library_folder, "MusicLibrary"
                    )
            # This is an important review-only outcome, not low-level archive
            # diagnostics: keep it visible after the compact logging phase.
            if review_only_empty_library:
                service.print("No finished library files yet; library archive/cleanup deferred until verified import.")

            # Save completion evidence for automatically imported albums.
            # Record successfully imported albums after archive verification
            for key, receipt in completed.items():
                album = albums[key]

                completed_issue = {
                    "import_name": key[0],
                    "album": album["album"],
                    "tracks": [
                        Path(track["path"]).resolve()
                        .relative_to(tag.staging_folder.resolve())
                        .as_posix()
                        for track in album["tracks"]
                    ]
                }

                try:
                    service.record_completed_review(completed_issue, receipt, originals_zip, library_zip)
                    recorded_count += 1
                    recorded_keys.add(key)
                except Exception as error:
                    error_count += 1
                    review_queue.append({**completed_issue, "status": "needs_review", "details": {"kind": "completion"},
                                         "reason": str(error), "error_type": type(error).__name__})

            # Remove completed albums from pending reviews
            review_queue = service.reconcile_review_queue(review_queue)
            service.save_review_queue(review_queue)

            service.print(
                f"Pending after verified imports: "
                f"{len(review_queue)}"
            )

            # Clean completed imports using the verified ledger,
            # including albums finished during earlier sessions.
            if discoveries is None and originals_zip is not None and library_zip is not None:
                with terminal.compact_operation("Verifying safe cleanup", root=tag.script_folder):
                    cleaned = service.auto_quarantine_archived_completed(
                        originals_zip, library_zip, allow_source_cleanup=allow_source_cleanup)
                    latest_purged = service.auto_purge_verified_quarantines(allow_source_cleanup=allow_source_cleanup)
                purged.extend(latest_purged)
                error_count += len(getattr(cleaned, "errors", [])) + len(getattr(latest_purged, "errors", []))

        except Exception as error:
            error_count += 1
            service.print(f"\nArchiving or cleanup deferred: {error}")
            service.print("Unfinished imports have not been approved for cleanup.")
            for key in completed:
                if key not in recorded_keys:
                    issue = service._album_issue(albums[key])
                    stale=[entry for entry in review_queue if entry.get('import_name')==issue['import_name']
                           and set(entry.get('tracks',()))==set(issue['tracks'])]
                    latest={'status':'archive_pending','details':{'kind':'completion'},
                            'reason':'Library import verified; archive pending: '+str(error),
                            'error_type':type(error).__name__}
                    if stale:stale[0].update(latest)  # retain any human saved choices
                    else:review_queue.append({**issue,**latest})
            service.save_review_queue(review_queue)
        service._ingest_report(recorded_count, already_verified,
                       sum(not service._archive_pending(entry) and not _waiting(entry) for entry in review_queue), error_count, cleaned, purged,
                       awaiting_cleanup=len(set(cleaned) - set(latest_purged)),
                       verified_library=len([key for key in completed if key not in recorded_keys]),
                       provider_waiting=sum(issue.get("details", {}).get("kind") == "provider_unavailable" for issue in review_queue))

        # A deliberately reviewed batch is not another request for manual work.
        needing_attention = [entry for entry in review_queue
                             if entry.get("review_status") != "reviewed"
                             and not service._archive_pending(entry) and not _waiting(entry)]
        archive_pending_count = sum(service._archive_pending(entry) for entry in review_queue)
        if archive_pending_count:
            service.print(f"\nMIXIE: {archive_pending_count} album(s) imported but awaiting source archive verification; no metadata review needed.")
        reviewed_pending_count = sum(entry.get('review_status') == 'reviewed' and not service._archive_pending(entry)
                                     for entry in review_queue)
        if reviewed_pending_count and not needing_attention:
            service.print(f"\nMIXIE: {reviewed_pending_count} reviewed album(s) are saved, not applied.")
            service.print("Use Review Manager → Apply Reviewed Albums when you decide to import them.")
        if needing_attention and os.environ.get("MIXIE_GUI_REVIEW") != "1":
            service.print(
                f"\nMIXIE: {len(needing_attention)} album(s) "
                "need your attention."
            )

            try:
                choice = terminal.review_prompt_with_timeout(
                    "Would you like to review them now? (y/N): ",
                    seconds=__import__('mixie_config').load()['review_timeout_seconds'],
                    reader=service.input,
                ).strip().casefold()
            except (KeyboardInterrupt, EOFError):
                choice = "n"

            if choice in ("y", "yes"):
                service.review_manager_menu(review_queue)
            else:
                service.print("Review postponed. Files remain in staging.")
