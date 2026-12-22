"""Choose a release and prepare a complete album plan without publishing music."""
from contextlib import nullcontext
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import audio
import lookup
import mixie_album_defaults as album_defaults
import mixie_cue
import mixie_recording_tags as recording_tags
import mixie_terminal as terminal
import os
import re
import review
import sys
import tag
from ingest import album_match, source_sequence


def plan_album(
    service, album, api_key, reviewed_decision=None, artwork_decision=None,
    manual_fields=None, interpretation=None, tag_edits=None, *, auto_mode=False
):
    """Resolve every staged track before any tags can be written.

    An explicit review supplies the interpretation. Otherwise the recording
    checks and catalog candidates establish a mapping. Both paths end by
    calculating metadata proposals for the same set of source paths.
    """
    if auto_mode and album.get("source_extra"):
        raise ValueError("The complete parent sequence is separate. Assign these extra songs to their release: "
                         + ", ".join(str((r.get("title") or [Path(r["path"]).name])[0]) for r in album["tracks"]))
    if any(row.get("unreadable") for row in album["tracks"]):
        raise ValueError("Unreadable audio or tags; original delivery retained for inspection.")
    paths = sorted(Path(track["path"]).resolve() for track in album["tracks"])
    source_issue = service._album_issue(album)
    source_manifest = service.completion_source_manifest(source_issue)
    # The US standard digital fallback applies only to a generic album name.
    # An explicit catalog/pressing reference must not be silently replaced.
    standard_album_preference = auto_mode and not service._source_names_explicit_edition(
        album.get("album"))
    fingerprint = service.completion_fingerprint(source_issue["import_name"], service._source_rows(source_issue, source_manifest), source_manifest)
    import reviewing.questions as questions
    saved_cover = None
    if auto_mode and not interpretation and source_manifest.get('provenance'):
        held = questions.held_track(fingerprint)
        if held:
            raise ValueError(f"Listening review: {held['file']} contains {held['heard']}. Replace that file or choose a reviewed interpretation.")
        if choice := questions.selected_cover(fingerprint):
            saved_cover = service._review_artwork_snapshot(choice)
    edits = service._validated_tag_edits(tag_edits, paths)
    decisions = service._decision_list(reviewed_decision)
    numbering = [item for item in decisions if item.get("field") in tag._NUMBERING_FIELDS]
    text = [item for item in decisions if item.get("field") not in tag._NUMBERING_FIELDS]
    common_decisions = [item for item in text if item.get("field") not in ("artist", "title")]
    terminal.publish_album_snapshot(album)
    display_name = terminal.mixie_events.display_album(album)
    terminal.header(f"Scanning: {display_name}", f"{len(paths)} track" + ('' if len(paths) == 1 else 's'))
    terminal.pass_status(1, "Audio fingerprint identification")
    evaluations, audits, prepared = [], [], {}
    overrides = {}
    if interpretation is not None:
        prepared = review.prepare_interpretation(album, interpretation, fingerprint)
        matched = prepared["matched"]
        tracklist = prepared["release_tracks"]
        identities = deepcopy(prepared["identities"])
        common = prepared["common"]
        folder_identity = prepared.get('folder_identity')
        compatible_ids = [interpretation["release_id"]] if interpretation.get("release_id") else []
        manual_fields = tag.validate_manual_metadata(manual_fields)
        if any(field in prepared["manual_fields"] and prepared["manual_fields"][field] != value
               for field, value in manual_fields.items()):
            raise ValueError("Saved manual metadata conflicts with the approved interpretation; review both choices.")
        manual_fields = {**manual_fields, **prepared["manual_fields"]}
        audits = [{"path": path, "status": "user_approved", "reason": "Explicit interpretation; not independently verified.",
                   "details": identities[str(path)], "existing": metadata}
                  for path, metadata in ((Path(track["path"]).resolve(), track) for track in album["tracks"])]
        if prepared["numbering_deferred"]:
            raise review.AlbumReviewRequired(review.issue_details(
                audits, [], "Approved interpretation still needs explicit full-release or offline totals."))
        selected_numbering = service._numbering_edit_approvals(matched, tracklist, edits, numbering,
            numbering_totals=prepared["numbering_totals"] if not interpretation.get("release_id") else None)
        proposals = (tag.propose_release_numbering(matched, tracklist, reviewed_decision=selected_numbering or None,
                                                   allow_partial=True)
                     if interpretation.get("release_id") else service._reviewed_numbering(matched, prepared["numbering_totals"]))
        overrides = dict(common)
    else:
        inspection_cache = album.pop('_fingerprint_cache', {})
        verbose = os.environ.get("MIXIE_VERBOSE", "0") == "1"
        if verbose and not terminal.mixie_events.enabled():
            audits = audio.audit_tracks(paths, api_key, cache=inspection_cache)
        else:
            # Genuine per-track status without modifying the scanner's API.
            output = sys.stdout
            observed = [0]
            by_path = {Path(row["path"]).resolve(): row for row in album["tracks"]}
            def progress(phase, index, total, path, result):
                if phase == "complete":
                    observed[0] += 1
                terminal.scan_event(phase, index, total, path, result,
                                    metadata=by_path.get(Path(path).resolve()), stream=output, events_only=verbose)
            with audio.audit_progress(progress), (nullcontext() if verbose else redirect_stdout(StringIO())):
                audits = audio.audit_tracks(paths, api_key, cache=inspection_cache)
            if observed[0] == 0:
                terminal.track_summary(audits, album["tracks"], tag_service=tag)
        existing = {Path(track["path"]).resolve(): track for track in album["tracks"]}
        for audit in audits:
            audit["existing"] = existing.get(Path(audit["path"]).resolve())
        if len(audits) != len(paths) or {Path(row["path"]).resolve() for row in audits} != set(paths):
            raise ValueError("Audio audit did not account for the full album inventory.")
        # A fully catalog-supported album must keep its original, independently
        # verified import/receipt path. For zero-match files, source organization
        # remains an early path. For albums with fingerprint matches, only try
        # source consistency *after* the catalog route has failed cleanly.
        source_reasons = []
        source_root_cache = []
        def local_asset_root():
            if not source_root_cache:
                source_root_cache.append(service.album_asset_root(album))
            return source_root_cache[0]
        reported_held_labels = False
        def source_first_plan(*, after_catalog=False, single_only=False, edition_only=False, match_recordings=False):
            nonlocal reported_held_labels
            if (not auto_mode or reviewed_decision is not None or artwork_decision is not None
                    or manual_fields or tag_edits):
                return None
            if not after_catalog and any(lookup._accepted_recording(row, independent=True) is not None
                                         for row in audits):
                return None
            import mixie_source_librarian
            edition_ids = source_sequence.edition_ids(album['tracks'], audits, evaluations) if after_catalog else None
            source_plan = mixie_source_librarian.propose_source_album(
                album, audits, source_manifest, fingerprint, local_asset_root(),
                allow_preliminary=after_catalog, reasons=source_reasons,
                **({'match_recordings': True} if match_recordings else {}),
                **({'selected_cover':saved_cover} if saved_cover else {}),
                edition_ids=edition_ids,
                search_singles=lambda artist, title: service._nominate_named_album_releases(title, artist, audits))
            if match_recordings and not source_plan:
                return None
            if edition_only and not (source_plan or {}).get('_label_edition_ids'):
                return None
            if single_only and not ((source_plan or {}).get('source_confidence') or {}).get('single_release_id'):
                return None
            if source_plan is None and after_catalog and not reported_held_labels:
                proposed = []
                for audit in audits:
                    proposed.extend(recording_tags.track_corrections(audit['existing'], audit))
                if proposed:
                    terminal.album_stage('Supported track tag changes await album verification')
                    terminal.show_proposed_changes(album['tracks'], {}, proposed, {'album': {}, 'tracks': {}},
                                                   tag_service=tag, artist=service._suggest_album_artist(album['tracks']), album=display_name)
                    reported_held_labels = True
            if source_plan is not None:
                terminal.pass_status(2, 'Source album consistency and artwork')
                if any(change.get('source') == recording_tags.SOURCE for change in source_plan['proposals']):
                    terminal.album_stage('Applying fingerprint-supported track labels to the supplied album')
                else:
                    terminal.album_stage('Organizing supplied album tags and cover')
                confidence = source_plan['source_confidence']
                if confidence.get('preserved_credits'):
                    terminal.album_stage(f"Kept supplied artist on {confidence['preserved_credits']} track(s). "
                                         "The title, album artist, fingerprint and closest duration agree.")
                if confidence.get('supplied_sequence'):
                    timed = confidence['timing_only']
                    terminal.album_stage(f"Kept supplied labels and order. {len(paths) - timed}/{len(paths)} "
                                         f"fingerprint matches, {timed} by tags and precise tracklist timing.")
                elif confidence.get('recording_sequence'):
                    terminal.album_stage(f"All {len(paths)} tracks fit one recording sequence across "
                                         f"{len(source_plan['_label_edition_ids'])} matching edition(s).")
                elif confidence.get('tag_tracklist'):
                    terminal.album_stage('Matched the supplied titles and artists one-to-one to a complete release tracklist.')
                elif confidence.get('whole_delivery_timing'):
                    terminal.album_stage(f"Matched all {len(paths)} supplied tracks to distinct positions on the named edition using timing and album context.")
                elif confidence.get('printed_title_editions'):
                    terminal.album_stage('Verified the printed track titles and recording IDs against the complete named edition.')
                for entry in confidence.get('listening_confirmations', ()):
                    terminal.album_stage(f"Listening confirmation: {entry['heard']} at disc {entry['disc']}, track {entry['position']}.")
                total = source_plan['release_totals']['album_total']
                terminal.album_stage(f"Source-organized: {confidence['edition']}, {len(paths)} supplied, "
                                     f"total {total or 'unknown'}, {confidence['independent_anchors']} recording anchors"
                                     + ("; catalog evidence incomplete" if confidence['provider_incomplete'] else ""))
                terminal.pass_status(3, 'Metadata corrections proposed (not written)')
                terminal.show_proposed_changes(album['tracks'], {}, source_plan['proposals'],
                                               {'album': {}, 'tracks': {}}, tag_service=tag,
                                               album=display_name,
                                               artist=source_plan['_batch_common']['album_artist'])
                terminal.final_status(len(source_plan['matched']))
            return source_plan

        if (auto_mode and source_manifest.get('provenance') and reviewed_decision is None and not manual_fields
                and not tag_edits and artwork_decision is None
                and (Path(tag.script_folder) / '.mixie_state' / 'cue-confirmations').is_dir()
                and any(key.casefold().endswith('.cue') for key in source_manifest.get('payload_hashes', {}))):
            import mixie_source_librarian
            cues = mixie_cue.album_tracks(album, source_manifest, local_asset_root())
            cue_audits = {Path(audit['path']).resolve(): audit for audit in audits}
            if mixie_source_librarian.confirmed_cue_tracks(cues, cue_audits, source_manifest):
                confirmed_plan = source_first_plan(after_catalog=True)
                if confirmed_plan:
                    return confirmed_plan
                # The other tracks may need the printed release lengths to distinguish candidates.

        early_source = source_first_plan()
        if early_source is not None:
            # A locally coherent album can still benefit from a named tracklist.
            # Query only for a completed no-hit lookup; provider outages keep the offline route.
            if (len(paths) > 1 and not early_source['partial'] and
                    all((r.get('evidence') or {}).get('matches') == [] and
                        (r.get('evidence') or {}).get('lookup_state') == 'complete' for r in audits)):
                import mixie_source_librarian
                lead = album_defaults.album_artist(album['tracks'])
                ids = service._nominate_named_album_releases(album['album'], lead, audits)
                if ids:
                    described = mixie_source_librarian.propose_source_album(
                        album, audits, source_manifest, fingerprint, local_asset_root(), allow_preliminary=True,
                        edition_ids=ids, **({'selected_cover':saved_cover} if saved_cover else {}))
                    if described and described['source_confidence'].get('tag_tracklist'):
                        return described
            return early_source
        compatible = []
        number_reasons = {f"{prefix}{field}{suffix}" for prefix in ("local_", "invalid_local_")
                          for field in tag._NUMBERING_FIELDS for suffix in (("_conflict",) if prefix == "local_" else ("",))}
        terminal.pass_status(2, "Album context and release comparison")
        if (standard_album_preference and len(paths) >= 3 and source_manifest.get('provenance')
                and album_match.worth_checking(audits)):
            terminal.album_stage("Checking the named album against all supplied fingerprints")
            sequence = source_first_plan(after_catalog=True, match_recordings=True)
            if sequence is not None:
                return sequence
        terminal.album_stage("Looking up album release editions...")
        candidate_ids = lookup.discover_release_candidates(
            audits, local_album=album["album"],
            local_artist=service._suggest_album_artist(album["tracks"]))
        # If a real audit provides no likely album (or all candidate memberships
        # are irrelevant), look up the user's NAMED album before exhaustive
        # per-recording retail editions. A text search only adds candidates:
        # evaluate_release_candidate still requires an audio-to-tracklist map.
        album_artist_hint = service._suggest_album_artist(album['tracks']) or album_defaults.album_artist(album['tracks'])
        if not album_artist_hint and len(album['tracks']) >= 3:
            # Consistent explicit album-artist tags still make a discovery
            # query possible when individual artist labels are missing.
            supplied = [v.strip() for row in album['tracks'] for v in row.get('album_artist') or ()
                        if isinstance(v, str) and v.strip()]
            with_artist = sum(any(isinstance(v, str) and v.strip() for v in row.get('album_artist') or ())
                              for row in album['tracks'])
            if (with_artist * 2 > len(album['tracks'])
                    and len({tag._normalize_label(v) for v in supplied}) == 1):
                album_artist_hint = supplied[0]
        named_candidates = []
        if (auto_mode and len(candidate_ids) <= 24 and album_artist_hint
                and (any(lookup._accepted_recording(row, independent=True) is not None for row in audits)
                     or source_manifest.get('provenance') and len(paths) >= 3 and all((r.get('evidence') or {}).get('matches') == []
                           and (r.get('evidence') or {}).get('lookup_state') == 'complete' for r in audits))
                and all(isinstance(row.get("assessment"), dict) for row in audits)):
            names = {lookup._discovery_album_key(value)
                     for value in service._album_discovery_names(album.get("album"))}
            named_membership = False
            for audit in audits:
                details = ([audit.get("details")] + [row.get("details") for row in
                           (audit.get("assessment") or {}).get("candidates") or ()
                           if isinstance(row, dict)])
                for detail in details:
                    if not isinstance(detail, dict):
                        continue
                    for release in detail.get("release-list") or ():
                        if (isinstance(release, dict) and release.get("id") in candidate_ids
                                and lookup._discovery_album_key(release.get("title")) in names):
                            named_membership = True
                            break
                    if named_membership:
                        break
                if named_membership:
                    break
            if not named_membership:
                named_candidates = service._nominate_named_album_releases(
                    album.get("album"), album_artist_hint, audits)
                if named_candidates:
                    candidate_ids = list(dict.fromkeys(named_candidates + candidate_ids))
                    terminal.album_stage(f"Exact named-album discovery nominated {len(named_candidates)} edition(s) for audio testing")
                elif not candidate_ids:
                    terminal.album_stage("No catalog release found by exact album/artist search; retaining review evidence")
        # A catalog-number suffix is a filename/edition hint, not a distinct
        # musical album. Search the exact core title early, but never let this
        # text-only discovery authorize a recording without audio evaluation.
        if auto_mode and len(candidate_ids) > 24:
            title_hint = album.get("album")
            artist_hint = service._suggest_album_artist(album["tracks"])
            if isinstance(title_hint, str) and artist_hint:
                core_title = re.sub(r"\s*\([A-Z]{2,}[- ]?\d{2,}\)\s*$", "", title_hint,
                                    flags=re.IGNORECASE).strip()
                if core_title != title_hint.strip():
                    try:
                        ranked = lookup.find_exact_album_releases(artist_hint, core_title)
                    except AssertionError:
                        raise
                    except (OSError, ValueError, TypeError, KeyError,
                            lookup.musicbrainzngs.MusicBrainzError):
                        ranked = []
                    if ranked:
                        candidate_ids = list(dict.fromkeys(ranked + candidate_ids))
                        terminal.album_stage(f"Catalog-suffix album search prioritized {len(ranked)} edition(s)")
        # Prioritize a named catalog pressing while staying within the same
        # 96-release budget. Search result order is never audio/edition proof.
        if auto_mode and len(candidate_ids) > 24:
            label = album.get("album")
            hint = service._suggest_album_artist(album["tracks"])
            catalog = re.fullmatch(r"(.+?)\s*\(([A-Za-z]{2,10})[- ](\d{2,8})\)\s*", label or "")
            if catalog and hint:
                named, code = catalog.group(1).strip(), f"{catalog.group(2)} {catalog.group(3)}"
                prioritized = service._online_album_call(
                    lookup.find_catalog_number_releases, audits, evaluations,
                    hint, named, code)
                if prioritized:
                    candidate_ids = list(dict.fromkeys(prioritized + candidate_ids))
                    terminal.album_stage(f"Catalog search nominated {len(prioritized)} edition(s) for audio verification")
        # Prioritize candidate evaluations using only already retrieved
        # recording-membership summaries. No source tag, fuzzy count, duration,
        # release status or media format is proof that a recording belongs here.
        # Soft count ranking replaces the old exact-count rejection: partial
        # albums and alternate editions must remain eligible for audio tests.
        if auto_mode:
            prior = list(candidate_ids)
            candidate_ids = lookup.prioritize_release_candidates(
                audits, candidate_ids, local_album=album.get("album"),
                local_artist=service._suggest_album_artist(album["tracks"]),
                delivered_count=len(paths))
            if candidate_ids != prior:
                terminal.album_stage(
                    f"Audio-first release shortlist reordered {len(candidate_ids)} candidates "
                    "(matched songs, album name, official status, approximate count/duration, digital edition)")
        parent_key = lookup.edition_name(album.get('album'))
        named_purchase = (len(paths) == 1 and bool(parent_key)
                          and parent_key != lookup.edition_name((album['tracks'][0].get('title') or ('',))[0])
                          and lookup._accepted_recording(audits[0], independent=True) is not None)
        owned_disc = {}
        if auto_mode and named_purchase and album_artist_hint and source_manifest.get('provenance'):
            import mixie_album_purchase
            owned_disc = mixie_album_purchase.owned_single_disc(album['tracks'][0])
            if owned_disc:
                members = (lookup._accepted_recording(audits[0], independent=True) or {}).get('release-list') or ()
                if not any(isinstance(r,dict) and r.get('id') in candidate_ids
                           and lookup.edition_name(r.get('title')) == parent_key
                           and lookup._positive_integer(r.get('track-count')) == len(owned_disc) for r in members):
                    try:
                        counted = lookup.find_exact_album_releases(album_artist_hint, album['album'], track_count=len(owned_disc))
                    except (ValueError, OSError, lookup.musicbrainzngs.MusicBrainzError):
                        counted = []
                    candidate_ids = list(dict.fromkeys(list(counted)[:5]+candidate_ids))
        scoped_candidates = (auto_mode and standard_album_preference and (len(paths) >= 3 or named_purchase)
                             and len(candidate_ids) > 24 and bool(service._album_discovery_names(album.get('album')))
                             and bool(source_manifest.get('provenance')) and all(
                                 (row.get('album') and len(row['album']) == 1 and
                                  lookup.edition_name(row['album'][0]) == lookup.edition_name(album['album']))
                                 for row in album['tracks']))
        cue_sequence = {}
        if scoped_candidates and len(paths) > 1 and any(
                name.casefold().endswith('.cue') for name in source_manifest.get('payload_hashes', {})):
            cue_sequence = mixie_cue.album_tracks(album, source_manifest, local_asset_root())
        removed = set()
        choice_summary = {}
        if auto_mode and (len(paths) > 1 or scoped_candidates):
            discovered = len(candidate_ids)
            if scoped_candidates:
                # Exact name discovery runs before individual edition downloads.
                named_candidates = service._nominate_named_album_releases(album.get('album'), album_artist_hint, audits)
                candidate_ids = list(dict.fromkeys(candidate_ids + named_candidates))
            candidate_ids, too_small, other_albums = lookup.delivery_candidates(
                audits, candidate_ids, album.get('album'), named_ids=named_candidates, scoped=scoped_candidates)
            if scoped_candidates and len(paths) > 1 and len(candidate_ids) > 8:
                layout_hint = {}
                if cue_sequence:
                    counts = {}
                    for cue in cue_sequence.values():
                        counts[cue['disc']] = cue['total']
                    layout_hint['disc_counts'] = tuple(counts[d] for d in sorted(counts))
                elif shape := source_sequence.layout(album['tracks']):
                    layout_hint['disc_counts'] = shape
                candidate_ids, indexed_short = lookup.filter_release_ids_by_audio_track_count(
                    candidate_ids, len(paths), minimum_only=True, **layout_hint)
                too_small.update(indexed_short)
            removed = too_small | other_albums
            if removed:
                choice_summary = {'discovered': discovered + len(set(named_candidates) - set(prior)), 'shortlisted': len(candidate_ids),
                                  'too_short': len(too_small), 'other_albums': len(other_albums)}
                terminal.album_stage(f"Whole delivery: {len(paths)} tracks, {len(candidate_ids)} candidate editions; "
                                     f"{len(too_small)} too short, {len(other_albums)} other-album appearances")
        from ingest.ownership import tagged_edition
        supplied_edition = tagged_edition(album) if auto_mode and len(paths)>1 else None
        if supplied_edition and supplied_edition not in removed:
            candidate_ids = [supplied_edition, *(rid for rid in candidate_ids if rid!=supplied_edition)]
        consensus_rules = {'standard_album_preference': standard_album_preference}
        if removed:
            consensus_rules['excluded_release_ids'] = removed
        from mixie_versions import paired_tracks, same_master_slot
        master_pairs = paired_tracks(album['tracks'])
        checked_ids = candidate_ids[:lookup.MAX_RELEASE_EVALUATIONS]
        # After a bounded first pass, search the *named album* itself rather
        # than checking an endless parade of compilation/retail releases.
        # This is discovery only; every returned release must still pass the
        # exact audio-to-tracklist evaluator and the normal import gates.
        targeted_done = bool(scoped_candidates)
        broad_album = scoped_candidates and len(paths) > 1 and len(checked_ids) > 3
        if broad_album:
            terminal.album_stage(f"Checking the first 3 editions against all {len(paths)} delivered tracks.")
        for release_index, release_id in enumerate(checked_ids, 1):
            if (auto_mode and not targeted_done and not compatible
                    and len(candidate_ids) > 24 and release_index == min(8, len(checked_ids))):
                targeted_done = True
                album_name = album.get("album")
                album_artist_hint = service._suggest_album_artist(album["tracks"])
                if (isinstance(album_name, str) and album_name.strip()
                        and tag._normalize_label(album_name) not in ("unknown album", "unknown", "untitled")
                        and album_artist_hint):
                    try:
                        targeted = lookup.find_exact_album_releases(album_artist_hint, album_name)
                    except AssertionError:
                        raise  # offline test guard: never hide unexpected provider calls
                    except (OSError, ValueError, TypeError, KeyError,
                            lookup.musicbrainzngs.MusicBrainzError):
                        targeted = []  # provider failure is not negative album evidence
                    if targeted:
                        consumed = set(checked_ids[:release_index])
                        front = [identifier for identifier in targeted
                                 if identifier not in consumed and identifier not in removed and isinstance(identifier, str)]
                        # Include newly discovered IDs in the retained audit set.
                        for identifier in front:
                            if identifier not in candidate_ids:
                                candidate_ids.append(identifier)
                        unique = list(dict.fromkeys(checked_ids[:release_index] + front + candidate_ids))
                        checked_ids[:] = unique[:lookup.MAX_RELEASE_EVALUATIONS]
                        terminal.album_stage(f"Exact album search prioritized {len(front)} release candidate(s)")
            if broad_album and release_index == 4:
                import mixie_source_librarian
                if cue_sequence:
                    by_cue_path = {Path(row['path']).resolve():row for row in audits}
                    listened = mixie_source_librarian.confirmed_cue_tracks(cue_sequence, by_cue_path, source_manifest)
                    problem = mixie_source_librarian._bound_cue_conflict(
                        cue_sequence, by_cue_path, album.get('album') or '', confirmed=listened)
                else:
                    problem = mixie_source_librarian.named_sequence_conflict(album, audits, evaluations)
                if problem:
                    raise review.AlbumReviewRequired(review.issue_details(audits, evaluations, problem))
                if not compatible:
                    fallback = source_first_plan(after_catalog=True, edition_only=not bool(cue_sequence))
                    if fallback is not None:
                        fallback['catalog_search'] = {**choice_summary, 'evaluated':len(evaluations), 'exhaustive':False}
                        terminal.album_stage(f"Used the supplied sequence after {len(evaluations)} detailed edition checks.")
                        return fallback
                terminal.album_stage('First three editions did not settle the whole delivery. Checking further candidates.')
            if auto_mode and not compatible and len(candidate_ids) > 24 and release_index == 13:
                fallback = source_first_plan(after_catalog=True)
                if fallback is not None:
                    fallback['catalog_search'] = {'discovered': len(candidate_ids),
                                                  'evaluated': len(evaluations), 'exhaustive': False}
                    terminal.album_stage(f"Retained source sequence after {len(evaluations)} of "
                                         f"{len(candidate_ids)} candidate editions; edition unresolved")
                    return fallback
            terminal.album_stage("Checking editions", release_index, len(checked_ids))
            evaluation = lookup.evaluate_release_candidate(audits, release_id, local_tracks=album["tracks"])
            evaluations.append(evaluation)
            mapping = evaluation["matched"]
            if auto_mode and master_pairs and mapping:
                slots = {(str(t.get('disc')),str(t.get('number'))):t for t in evaluation.get('tracklist') or ()}
                if any(path in master_pairs and not same_master_slot(master_pairs[path],
                        ' & '.join(existing[path].get('artist') or ()),slots.get(tuple(map(str,pos)),{}))
                        for pos,source in mapping.items() for path in (Path(source).resolve(),)):
                    continue
            fully_accounted = (bool(mapping) and len(mapping) == len(paths)
                               and {Path(path).resolve() for path in mapping.values()} == set(paths)
                               and not evaluation.get("errors")
                               and getattr(evaluation["tracklist"], "complete", True))
            if (auto_mode and fully_accounted and len(paths) == len(evaluation['tracklist']) == 1
                    and source_manifest.get('provenance')):
                row = album['tracks'][0]
                parent = lookup.edition_name(album.get('album'))
                song = lookup.edition_name((row.get('title') or ('',))[0])
                if (parent and parent not in (('unknown','album'),('unknown',),('untitled',))
                        and parent != song and row.get('album') and lookup.edition_name(row['album'][0]) == parent
                        and len(service._album_discovery_names(album.get('album'))) == 1):
                    release_parent = service._online_album_call(lookup.get_release_metadata, audits, evaluations, release_id)
                    if lookup.edition_name(release_parent.get('album')) != parent:
                        continue
            is_partial_album = len(mapping) < len(evaluation["tracklist"])
            only_numbering = set(evaluation["reasons"]) <= number_reasons | {
                "resolved_by_independent_anchors", "resolved_by_whole_album_fingerprints",
                "resolved_by_audio_verified_title", "resolved_by_album_context", "missing_release_tracks"}
            if not fully_accounted or not (evaluation["status"] == "complete" or only_numbering):
                continue
            # Never authorize an explicitly nonofficial catalog entry as the
            # automatic baseline. Retain its evaluated evidence for review;
            # missing/contradictory status is *unknown*, not proof of Official.
            if auto_mode and lookup.release_is_known_unofficial(audits, release_id):
                continue
            # In automatic mode, a release can account for EVERY supplied audio
            # file without claiming that the user owns all of its tracks.
            # Single-song album inference is handled by a separate, stricter
            # album-identity policy below.
            if is_partial_album:
                independent_count = sum(lookup._accepted_recording(row, independent=True) is not None for row in audits)
                single_partial = False
                if auto_mode and len(paths) == 1 and independent_count == 1:
                    try:
                        single_partial = service._independent_named_single_partial(
                            album, audits, evaluation, source_manifest)
                    except AssertionError:
                        raise
                    except (OSError, ValueError, TypeError, KeyError, lookup.musicbrainzngs.MusicBrainzError):
                        single_partial = False  # provider missing = no approval
                if (not auto_mode or source_manifest.get("provenance") is None
                        or (independent_count < 3 and not single_partial)):
                    # Unnamed/ambiguous single-file partials still need review.
                    # Three independently accepted tracks keep the established
                    # strongly anchored partial-release path.
                    continue
            remote = {(int(track["disc"]), int(track["number"])): track for track in evaluation["tracklist"]}
            signature = tuple(sorted((str(Path(path).resolve()), int(disc), int(number),
                                      remote[(int(disc), int(number))]["recording_id"])
                                     for (disc, number), path in mapping.items()))
            compatible.append((release_id, evaluation, signature))
            # Stop early only when complete membership evidence has excluded
            # every unchecked competitor. A first good pressing alone cannot
            # settle recording versions or an alternative musical sequence.
            if auto_mode and not is_partial_album:
                remaining = [identifier for identifier in candidate_ids
                             if identifier not in {row['release_id'] for row in evaluations}]
                consensus = lookup.compare_release_candidate_reports(
                    audits, evaluations, unexamined_release_ids=remaining,
                    **consensus_rules)
                if consensus['status'] == 'complete':
                    break
        if auto_mode and len(paths) == 1 and source_manifest.get('provenance'):
            anchor = lookup._accepted_recording(audits[0], independent=True) or {}
            source_title = (album['tracks'][0].get('title') or ('',))[0]
            if anchor and not recording_tags.same_song_label(source_title, anchor.get('title')):
                parent_plan = source_first_plan(after_catalog=True, edition_only=True)
                if (parent_plan or {}).get('source_confidence', {}).get('parent_release_id'):
                    return parent_plan
        if (auto_mode and len(paths) >= 3 and re.search(r'\b(?:edit|mix|version|edition|remaster(?:ed)?)\b',
                                                        album.get('album') or '', re.I)):
            edition_plan = source_first_plan(after_catalog=True, edition_only=True)
            if edition_plan:
                return edition_plan
        if (auto_mode and len(paths) == 1 and len(compatible) > 1 and source_manifest.get('provenance')
                and recording_tags.unspecified_parent((album['tracks'][0].get('title') or ('',))[0], album.get('album'))):
            # Both official albums and singles can contain exactly the same recording.
            # A lone file without a stronger parent can choose the official single.
            types = {service._online_album_call(lookup.get_release_metadata, audits, evaluations, rid).get('release_type')
                     for rid, _, _ in compatible}
            if 'Single' in types and types != {'Single'}:
                single_plan = source_first_plan(after_catalog=True, single_only=True)
                if single_plan is not None:
                    return single_plan
        scanned_ids = {row.get("release_id") for row in evaluations}
        unexamined_ids = [identifier for identifier in candidate_ids if identifier not in scanned_ids]
        if unexamined_ids:
            evaluations.append({
                "release_id": None, "status": "partial", "matched": {}, "missing": [], "review": paths,
                "reasons": ["release_evaluation_budget_exhausted"], "tracklist": [], "errors": [],
                "unexamined_release_ids": unexamined_ids,
            })
            if not auto_mode or not compatible:
                fallback = source_first_plan(after_catalog=True)
                if fallback is not None:
                    return fallback
                problem = source_reasons[-1] if source_reasons else None
                budget = f"Release evaluation budget exhausted after {len(scanned_ids)} checks."
                if isinstance(problem, review.TrackReviewProblems):
                    problem = review.TrackReviewProblems([
                        (path, f'{message} {budget}') for path, message in problem.by_path.items()])
                else:
                    problem = f"{budget} {problem or 'Unexamined candidates require review.'}"
                raise service._identity_review_error(audits, evaluations, problem)
            # Full albums must pass the cross-release consensus gate below.
            # For a partially supplied album, require independent audio anchors,
            # managed provenance and a named parent before allowing the standard
            # baseline preference to proceed. Preserve all unexamined candidates
            # in the evidence instead of calling them disproven.
            partial_candidates = any(len(item[1]["tracklist"]) != len(paths)
                                     for item in compatible)
            if partial_candidates:
                anchors = sum(lookup._accepted_recording(row, independent=True) is not None
                              for row in audits)
                known_album = (isinstance(album.get("album"), str)
                               and tag._normalize_label(album["album"])
                               not in ("unknown album", "unknown", "untitled"))
                if (anchors < 3 or len(paths) < 3
                        or source_manifest.get("provenance") is None or not known_album):
                    raise service._identity_review_error(
                        audits, evaluations, "Partial album still lacks sufficient evidence to choose a baseline.")
                terminal.album_stage(
                    f"Using audio-supported partial album; {len(unexamined_ids)} retail candidate(s) retained as unknown")
        if not compatible:
            fallback = source_first_plan(after_catalog=True)
            if fallback is not None:
                return fallback
            raise service._identity_review_error(
                audits, evaluations, source_reasons[-1] if source_reasons else
                "No complete, independently supported release mapping; review identity/release evidence.")
        if auto_mode:
            if any(len(item[1]['tracklist']) == len(paths) for item in compatible):
                consensus = lookup.compare_release_candidate_reports(
                    audits, evaluations, unexamined_release_ids=unexamined_ids,
                    **consensus_rules)
                if consensus['status'] != 'complete':
                    fallback = source_first_plan(after_catalog=True)
                    if fallback is not None:
                        return fallback
                    from mixie_source_librarian import named_sequence_conflict
                    conflict = named_sequence_conflict(album, audits, evaluations)
                    if not conflict and source_reasons and isinstance(source_reasons[-1], review.TrackReviewProblems):
                        conflict = source_reasons[-1]
                    reason = ', '.join(consensus['reasons'])
                    if isinstance(conflict, review.TrackReviewProblems):
                        by_path = [(p, f'{message} ({reason})') for p, message in conflict.by_path.items()]
                        conflict = review.TrackReviewProblems(by_path)
                    else:
                        conflict = f'{conflict or "Choose a release to compare track order and versions."} ({reason})'
                    raise service._identity_review_error(audits, evaluations, conflict)
            anchors = sum(lookup._accepted_recording(row, independent=True) is not None for row in audits)
            cohort_supported = any(("resolved_by_whole_album_fingerprints" in
                                    item[1].get("reasons", ()) or
                                    "resolved_by_audio_verified_title" in item[1].get("reasons", ()) or
                                    "resolved_by_album_context" in item[1].get("reasons", ())) and
                                   len(item[1].get("matched", {})) == len(paths) == len(item[1].get("tracklist", ()))
                                   for item in compatible)
            if anchors < (1 if len(paths) == 1 else 2) and not cohort_supported:
                raise service._identity_review_error(audits, evaluations,
                    "Album context lacks independent fingerprint anchors.")
            complete = [item for item in compatible if len(item[1]["tracklist"]) == len(paths)]
            pool = complete or compatible
            if owned_disc and not complete:
                same_disc = [item for item in pool if mixie_album_purchase.matches_owned_disc(item[1],owned_disc)
                             and service._online_album_call(lookup.get_release_metadata, audits, evaluations, item[0]).get('status') == 'Official']
                if same_disc:
                    pool = same_disc
                    terminal.album_stage(f"The purchase and the complete {len(owned_disc)}-track library sequence agree with an official edition.")
                else:
                    terminal.album_stage(f"Purchase and library indicate {len(owned_disc)} tracks. The catalog candidate verifies this song and slot; the existing library copy keeps its own numbering.")
            if len(paths) == 1 and not complete and len(pool) > 1:
                stated = tag.get_track_totals(album['tracks'][0])
                if len(stated) == 1 and len({item[2] for item in pool}) > 1:
                    standard = [item for item in pool if len(item[1]['tracklist']) in stated
                                and all(str(t.get('disc')) == '1' for t in item[1]['tracklist'])
                                and service._online_album_call(lookup.get_release_metadata, audits, evaluations, item[0]).get('status') == 'Official']
                    if len(standard) >= 2 and len({item[2] for item in standard}) == 1:
                        pool = standard
                        terminal.album_stage('Official editions matching the supplied disc total agree on the purchased track position.')
            if len(paths) == 1 and not complete:
                # Two compatible parent editions with different album positions
                # are not equivalent numbering evidence for a lone file.
                # Never select the shortest retail album as a guess.
                mapped_positions = {
                    (next(iter(item[1]["matched"])),
                     next(row.get("recording_id") for row in item[1]["tracklist"]
                          if (int(row["disc"]), int(row["number"])) == next(iter(item[1]["matched"]))))
                    for item in pool}
                if len(mapped_positions) != 1:
                    raise service._identity_review_error(audits, evaluations,
                        "Named partial release editions disagree on recording position; review required.")
            # Source-number agreement is NOT release evidence. Distinct full
            # musical orders/IDs require a real comparison, not guessing the
            # standard release by whichever edition preserves bad source tags.
            if complete and len({lookup._musical_song_signature(item[1]) for item in complete}) > 1:
                raise service._identity_review_error(audits, evaluations,
                    "Verified releases disagree on audio sequence or recording identity; standard edition unclear.")
            # Whole-album cohort support must not silently choose between
            # incompatible complete musical sequences (e.g. clean/explicit).
            if anchors < 2 and len({lookup._musical_song_signature(item[1]) for item in pool}) > 1:
                raise service._identity_review_error(audits, evaluations,
                    "Fingerprint-supported releases disagree on recording identities or order.")
            # A partially supplied collection needs a definite parent album
            # rather than arbitrarily choosing a larger bonus release.
            if not complete and album.get("album") in (None, "Unknown Album"):
                raise service._identity_review_error(audits, evaluations,
                    "Untagged partial album has no unique parent album yet.")
            def rank(item):
                candidate = item[1]
                media = len({int(row["disc"]) for row in candidate["tracklist"]})
                # Never reward existing source track numbers: those are what
                # we are trying to REPAIR. Prefer a complete, simple musical
                # representation, then a stable release identifier.
                return (len(candidate["tracklist"]), media, str(item[0]))
            representative = min(pool, key=rank)
            selected_signature = lookup._musical_song_signature(representative[1])
            compatible = [row for row in pool if lookup._musical_song_signature(row[1]) == selected_signature]
            # When the source names no deliberate retail pressing or edition,
            # choose the user's preferred regional representation among the
            # *already audio-verified and musically equivalent* releases.
            if standard_album_preference:
                representative = service._preferred_music_release(
                    compatible, album["tracks"], standard_us_digital=True)
            terminal.album_stage(f"Music-first match: {len(compatible)} equivalent release(s); "
                                 f"{len(paths)} of {len(representative[1]['tracklist'])} album tracks present")
        else:
            # Compare MUSIC, not retail media. CD, digital and vinyl may divide
            # identical ordered recordings among different physical discs.
            # The full, distinct audio identities must still agree; bonus editions
            # with absent tracks are never complete compatible matches.
            signatures = {service._musical_release_signature(item[1]) for item in compatible}
            terminal.album_stage(f"Equivalent musical editions: {len(compatible)} releases / {len(signatures)} tracklist groups")
            if len(signatures) != 1:
                raise review.AlbumReviewRequired(review.issue_details(
                    audits, evaluations, "Compatible releases disagree on musical order or recording identities."))
            unknown_release_reasons = {"release_lookup_unavailable", "remote_tracklist_incomplete",
                                       "empty_release_tracklist", "invalid_release_positions_or_identity"}
            uncertain = [item for item in evaluations if item.get("errors")
                         or not getattr(item["tracklist"], "complete", True)
                         or unknown_release_reasons.intersection(item["reasons"])]
            # An unknown retail release is not negative evidence against an entire
            # independently anchored album. For a multi-song album, allow a fully
            # accounted compatible recording sequence to win if >=75% of its tracks
            # have independently verified audio IDs and no checked full competitor
            # disagrees. Never use the unknown release as metadata/numbering proof.
            # One-song releases and weakly anchored albums retain strict review.
            anchored = sum(lookup._accepted_recording(item, independent=True) is not None for item in audits)
            sufficient = len(paths) >= 3 and anchored * 4 >= len(paths) * 3
            chosen_mapping = compatible[0][1]
            chosen_remote = {(int(row["disc"]), int(row["number"])): row["recording_id"]
                             for row in chosen_mapping["tracklist"]}
            chosen_by_source = {Path(owner).resolve(): chosen_remote[position]
                                for position, owner in chosen_mapping["matched"].items()}
            known_conflict = False
            for partial in uncertain:
                if not isinstance(partial.get("matched"), dict):
                    known_conflict = True
                    break
                partial_remote = {(int(row["disc"]), int(row["number"])): row["recording_id"]
                                  for row in partial.get("tracklist", [])
                                  if isinstance(row, dict) and str(row.get("disc", "")).isdigit()
                                  and str(row.get("number", "")).isdigit()
                                  and isinstance(row.get("recording_id"), str)}
                for position, owner in partial["matched"].items():
                    if (position not in partial_remote or
                            partial_remote[position] != chosen_by_source.get(Path(owner).resolve())):
                        known_conflict = True
                        break
            if uncertain and (not sufficient or known_conflict):
                raise service._identity_review_error(
                    audits, evaluations, "A competing release may change an unresolved recording; review its evidence.")
            if uncertain:
                terminal.album_stage(f"  {len(uncertain)} incomplete retail edition(s) ignored; "
                                     "complete audio-supported album sequence retained")
        # Prefer the normalized one-disc album if no explicit source evidence
        # calls for several discs. Never erase genuine multi-disc structure.
        release_id, evaluation, _unused = (service._preferred_music_release(compatible, album["tracks"])
                                              if not auto_mode else representative)
        selected = next((item for item in compatible if item[0]==supplied_edition
                         and len(item[1]['tracklist'])==len(paths)),None)
        if selected:
            release_id, evaluation, _unused = selected
            compatible = [selected]
        compatible_ids = [item[0] for item in compatible]
        automatic_partial = auto_mode and len(evaluation["tracklist"]) > len(paths)
        tracklist = [{**track, "disc": str(int(track["disc"])), "number": str(int(track["number"]))}
                     for track in evaluation["tracklist"]]
        matched = {(str(disc), str(number)): Path(path).resolve() for (disc, number), path in evaluation["matched"].items()}
        common = dict(service._online_album_call(lookup.common_release_metadata, audits, evaluations, compatible_ids))
        folder_identity = common.pop('folder_identity', None)
        if len(paths) == 1 and not (common.get("album") and common.get("album_artist")):
            raise review.AlbumReviewRequired(review.issue_details(audits, evaluations, "Single-track release editions disagree."))
        # Personal library convention: an independently verified one-track
        # Single with a matching canonical song/album title is filed as
        # "Song Name (Single)".  Never relabel a real one-track album, EP,
        # distinct named single, or a release with unverified primary type.
        if auto_mode and len(paths) == len(tracklist) == 1 and compatible_ids:
            album_title = common.get("album")
            song_title = tracklist[0].get("title")
            if (isinstance(song_title, str) and song_title.strip()
                    and isinstance(album_title, str) and album_title.strip()):
                base_title = re.sub(r"\s*(?:\(single\)|[-–—]\s*single)\s*$",
                                    "", song_title.strip(), flags=re.I).strip()
                base_album = re.sub(r"\s*(?:\(single\)|[-–—]\s*single)\s*$",
                                    "", album_title.strip(), flags=re.I).strip()
                if (base_title and tag._normalize_label(base_title) == tag._normalize_label(base_album)):
                    kinds = []
                    for edition in compatible_ids:
                        metadata = service._online_album_call(lookup.get_release_metadata, audits, evaluations, edition)
                        kinds.append(str(metadata.get("release_type") or "").strip().casefold())
                    if kinds and all(kind == "single" for kind in kinds):
                        common["album"] = f"{base_title} (Single)"
        identities = {}
        by_path = {Path(row["path"]).resolve(): row for row in audits}
        remote = {(str(track["disc"]), str(track["number"])): track for track in tracklist}
        for position, path in matched.items():
            audit = by_path[path]
            identifier = remote[position]["recording_id"]
            details = audit.get("details")
            if not details or details.get("id") != identifier:
                details = next((row.get("details") for row in audit.get("assessment", {}).get("candidates", [])
                                if row.get("recording_id") == identifier and row.get("status") == "verified"), None)
            if not details and auto_mode:
                details = (evaluation.get("title_matched_candidates") or {}).get(str(path))
            if not details and auto_mode and str(path) in (evaluation.get("album_context_paths") or ()):
                # The album/release and one-to-one song position are supported,
                # not a standalone AcoustID recording identification. Use the
                # catalog's song title and corroborated album artist without
                # claiming an independently verified recording version.
                lead = common.get("album_artist")
                if isinstance(lead, str) and lead.strip():
                    details = {"id": identifier,
                               "title": remote[position].get("recording_title") or remote[position]["title"],
                               "artist-credit-phrase": lead}
            if not details:
                raise review.AlbumReviewRequired(review.issue_details(audits, evaluations, "Mapped identity lacks confirmed recording details."))
            # A canonical recording title must not erase corroborated release versions.
            # Retail formats can assign the SAME song different physical disc
            # positions. Compare the title belonging to this actual source
            # recording in each mapping, not the chosen edition's position.
            release_titles = []
            for _edition_id, other, _signature in compatible:
                other_position = next((index for index, owner in other["matched"].items()
                                       if Path(owner).resolve() == path), None)
                if other_position is None:
                    raise ValueError("Equivalent album edition lost a mapped recording.")
                release_titles.append(next(track["title"] for track in other["tracklist"]
                                           if (int(track["disc"]), int(track["number"])) == other_position))
            if not auto_mode and len({service._edition_title_key(title) for title in release_titles if title}) > 1:
                raise review.AlbumReviewRequired(review.issue_details(
                    audits, evaluations, "Compatible release version titles disagree; review the edition."))
            title = details.get("title")
            release_title = next((t["title"] for t in evaluation["tracklist"]
                                  if (str(t["disc"]), str(t["number"])) == position), release_titles[0])
            version = re.match(r"^(.*?)(?:\s*[\(\[]|\s+-\s+)(.+)$", release_title or "")
            if version and lookup.normalize_title(version[1]) == lookup.normalize_title(title or ""):
                title = release_title
            if auto_mode:
                try:
                    title, primary = service._feature_aware_identity(details, release_title, title, by_path[path]["existing"])
                except ValueError as error:
                    raise service._identity_review_error(
                        audits, evaluations, f'{path.name}: {error}') from error
                # A title-alias mapping may use a different genuine MBID. Keep
                # the audio-supported identity rather than claiming the file has
                # the release's distinct recording identifier.
                identity_details = {"recording_id": details.get("id", identifier), "title": title,
                                    "artist": primary, "verified": True, "user_approved": False}
            else:
                identity_details = {**details, "title": title, "verified": True, "user_approved": False}
            identities[str(path)] = tag.validate_recording_identity(identity_details)
        layout = edits["album"].get("disc_layout", "auto")
        actual_discs = len({int(row["disc"]) for row in tracklist})
        if layout == "single" and actual_discs != 1 or layout == "multiple" and actual_discs < 2:
            raise ValueError("Chosen Disc Layout disagrees with the independently identified release.")
        selected_numbering = service._numbering_edit_approvals(matched, tracklist, edits, numbering)
        # Existing track positions may be shuffled or incorrectly tagged.
        # Only an independently mapped, complete musical edition can override
        # those tags without user approval. No filename or local number is
        # accepted as identity evidence for this choice.
        anchor_count = sum(lookup._accepted_recording(row, independent=True) is not None
                           for row in audits)
        cohort_positions = (any(reason in evaluation.get("reasons", ()) for reason in
                                ("resolved_by_whole_album_fingerprints", "resolved_by_audio_verified_title",
                                 "resolved_by_album_context"))
                            and len(matched) == len(paths) == len(tracklist))
        automatic_positions = (auto_mode and not selected_numbering
                               and ((anchor_count == len(paths))
                                    or (anchor_count >= 2 and anchor_count * 2 >= len(paths))
                                    or cohort_positions)
                               and (evaluation.get("status") == "complete" or
                                    set(evaluation.get("reasons", ())) <= number_reasons | {
                                        "resolved_by_independent_anchors", "resolved_by_whole_album_fingerprints",
                                        "resolved_by_audio_verified_title", "resolved_by_album_context", "missing_release_tracks"})
                               and len(matched) == len(paths)
                               and all(item.get("status") == "complete" or
                                       set(item.get("reasons", ())) <= number_reasons | {
                                           "resolved_by_independent_anchors", "resolved_by_whole_album_fingerprints",
                                           "resolved_by_audio_verified_title", "resolved_by_album_context", "missing_release_tracks"}
                                       for _, item, _ in compatible))
        proposals = tag.propose_release_numbering(matched, tracklist,
                         reviewed_decision=selected_numbering or None,
                         allow_partial=automatic_partial,
                         independently_verified=bool(automatic_positions),
                         # A fully accounted, independently identified parent
                         # may repair a source total even when a *position*
                         # replacement needs stronger independent anchors.
                         independently_verified_totals=bool(auto_mode and not selected_numbering
                             and len(matched) == len(paths) and compatible_ids))
        if auto_mode:
            corrected = sum(1 for item in proposals if item['field'] in ('track_number', 'disc_number')
                            and item.get('verified_release_position'))
            terminal.album_stage(f"Verified release order: {len(matched)} tracks; "
                                 f"{corrected} incorrect position tag(s) will be repaired")
        release_type = service._corroborated_release_type(album, common, compatible_ids, audits)
        # An explicit date choice is applied after copy verification; it must
        # not be rejected by the release-date proposal before it can be used.
        # Existing exact metadata approvals still win and are never erased.
        proposal_common = dict(common)
        for edited_field in ("album", "album_artist"):
            if edited_field in edits["album"]:
                proposal_common.pop(edited_field, None)
        if manual_fields and "date" in manual_fields and not any(
                item.get("field") == "date" for item in common_decisions):
            proposal_common.pop("date", None)
        if auto_mode:
            approved={d.get('field') for d in common_decisions}
            for field in ('album','album_artist','date'):
                if field not in approved:proposal_common.pop(field,None)
        proposals += tag.propose_common_metadata(matched, proposal_common, reviewed_decision=common_decisions or None,
                                                 release_type=release_type)
        # Shared original album tags can fill gaps after the full verified
        # mapping, without using track names/artist credits as release proof.
        proposals += tag.propose_consistent_album_tags(matched, common, album["tracks"])
        # An entire independently mapped release can support a cautious missing
        # album-artist fill when its original track credits share one lead act.
        if not common.get("album_artist") and not any(track.get("album_artist") for track in album["tracks"]):
            inferred = service._suggest_album_artist(album["tracks"])
            if inferred:
                proposals.extend({"path": path, "field": "album_artist", "value": inferred,
                                  "verified": False, "source": "unanimous_primary_track_artist"}
                                 for path in matched.values())
    service._edited_identity(identities, edits)
    effective = service._effective_text_decisions(text, paths)
    if interpretation is not None:
        # Two independent approvals cannot silently choose different output values.
        for (path, field), item in effective.items():
            metadata = tag.read_track_metadata(path)
            reference = (identities[str(path)].get(field) if field in ("title", "artist")
                         else manual_fields.get(field, common.get(field)))
            if (metadata is None or metadata[field] != (item.get("existing_value"),)
                    or reference is None or str(reference) != item.get("reference_value")
                    or str(reference) != item.get("value")):
                raise ValueError("Saved metadata approval conflicts with this interpretation or its reference; review both choices.")
    for (path, field), item in effective.items():
        if field in ("title", "artist"):
            metadata = tag.read_track_metadata(path)
            if (metadata is None or metadata[field] != (item.get("existing_value"),)
                    or item.get("reference_value") != identities[str(path)][field]):
                raise ValueError("Source or reference identity text changed since review.")
            identities[str(path)].update({field: item["value"], "verified": False, "user_approved": True})
    label_changes = []
    if (auto_mode and interpretation is None and not reviewed_decision and not tag_edits
            and source_manifest.get('provenance')):
        audit_by_path = {Path(row['path']).resolve(): row for row in audits}
        for track in album['tracks']:
            path = Path(track['path']).resolve()
            label_changes.extend(recording_tags.track_corrections(track, audit_by_path[path], identities[str(path)]))
    supported_credits = {change['path'] for change in label_changes if change['field'] == 'artist'}
    if interpretation is None:
        for metadata in album["tracks"]:
            path = Path(metadata["path"]).resolve()
            credit = identities[str(path)]["artist"]
            if (metadata.get("artist") and (path, "artist") not in effective
                    and "artist" not in edits["album"] and "artist" not in edits["tracks"].get(str(path), {})
                    and tuple(tag._normalize_label(value) for value in metadata["artist"])
                    != (tag._normalize_label(credit),)):
                if not (auto_mode and len(metadata['artist']) == 1 and
                        (path in supported_credits or tag.joint_credit_equivalent(metadata['artist'][0], credit) or
                         (service._primary_credit(metadata['artist'][0]) == tag._normalize_label(credit)
                          and re.search(r'\b(?:feat\.?|ft\.?|featuring)\b', identities[str(path)]['title'], re.I)) or
                         # A verified full musical release can correct a source
                         # comma-separated guest credit to its matched primary
                         # recording artist. Other performers / joint acts remain
                         # guarded. This never changes the original download.
                         (automatic_positions and not automatic_partial
                          and identities[str(path)].get('verified') is True
                          and not identities[str(path)].get('user_approved')
                          and len(matched) == len(paths)
                          and len(tracklist) == len(paths)))):
                    conflict = tag.MetadataConflictError("artist", path, metadata["artist"], credit)
                    if auto_mode and automatic_positions and not automatic_partial:
                        # A genuine credit conflict must defer the whole import, but
                        # must not discard independently established album positions.
                        # This evidence is source-bound and ONLY supplies numbering
                        # hints to human review; it approves no artist or recording.
                        root = Path(tag.staging_folder).resolve()
                        positions = {Path(owner).resolve().relative_to(root).as_posix():
                                     [int(disc), int(number)]
                                     for (disc, number), owner in matched.items()}
                        totals = service._release_totals(tracklist)
                        if (len(positions) == len(paths)
                                and totals["album_total"] == len(paths)):
                            conflict.release_numbering = {
                                "source_fingerprint": fingerprint,
                                "release_id": release_id,
                                "positions": positions,
                                "track_totals": totals["track_totals"],
                                # Album metadata is independently corroborated
                                # before the track-credit conflict; bind it to
                                # this same exact staged-source fingerprint.
                                "album_metadata": {field: common[field] for field in
                                                   ("album_artist", "date")
                                                   if isinstance(common.get(field), str)
                                                   and common[field].strip()},
                            }
                            conflict.release_audit = review.issue_details(
                                audits, evaluations,
                                "Independent album positions verified; artist credit needs review.")
                    raise conflict
    # Once recording-to-release identity is independently established, a local
    # dominant lead artist or a genuine mixed-artist compilation supplies an
    # album-artist fallback. These guesses never authenticate recording IDs.
    artist = (common.get('album_artist') or service._suggest_album_artist(album['tracks'])
              or service._suggest_compilation_album_artist(album['tracks']))
    # A consistent genre from *other albums* by the same identified artist is
    # descriptive metadata, not release-verification evidence. No online guess.
    source_has_genre = any(not tag.is_uncertain_genre(value)
                           for row in album['tracks'] for value in row.get('genre', ()))
    genre_hint = (service._catalog_genre_hint(album, artist)
                  if auto_mode and artist and not source_has_genre
                  and artist != 'Various Artists' else None)
    auto_album_fields = (service._auto_album_metadata(album,common,evaluation,artist_hint=artist,genre_hint=genre_hint)
                         if auto_mode and interpretation is None else {})
    blocked=set(edits.get('album',()))|set(manual_fields or {})
    blocked.update(item.get('field') for item in common_decisions)
    for field in blocked:auto_album_fields.pop(field,None)
    required_common = dict(common)
    if auto_album_fields.get('date'):
        if not required_common.get('date'):
            required_common['date'] = auto_album_fields['date']
    proposals += tag.propose_required_album_metadata(matched, required_common, manual_fields=manual_fields,
                                                      contextual_genre=genre_hint,
                                                      allow_unclassified=auto_mode,
                                                      canonical_genre=auto_album_fields.get('genre'))

    proposals.extend(label_changes)
    terminal.pass_status(3, "Metadata corrections proposed (not written)")
    terminal.show_proposed_changes(album["tracks"], identities, proposals, edits,
                                   tag_service=tag, album=display_name, artist=artist)
    # Select verified artwork for this album
    service.print("\nSelecting album artwork...")
    artwork = saved_cover or service.select_album_art(
        album, compatible_ids, artwork_decision=artwork_decision, matched=matched
    )
    if os.environ.get("MIXIE_VERBOSE", "0") == "1":
        service.print(f"Artwork selected: {artwork['source']}")
    if prepared.get("partial"):
        service.print(f"  User-approved interpretation: {len(prepared.get('missing', []))} release positions absent; not independently verified.")
    terminal.final_status(len(matched))
    if os.environ.get("MIXIE_VERBOSE", "0") == "1":
        service.print(f"Compatible releases: {len(compatible_ids)}")
        service.print(f"Metadata corrections proposed: {len(proposals)}")

    return {
        "proposals": proposals,
        **({"catalog_search": {**choice_summary, "evaluated": sum(bool(e.get("release_id")) for e in evaluations)}}
           if locals().get("choice_summary") else {}),
        "auto_album_fields": auto_album_fields,
        **({'folder_identity': folder_identity} if folder_identity else {}),
        "artwork": artwork,
        "matched": matched,
        "compatible_ids": compatible_ids,
        "reviewed_decision": reviewed_decision,
        "artwork_decision": artwork_decision,
        "manual_fields": tag.validate_manual_metadata(manual_fields),
        "tag_edits": edits,
        "identities": identities, "audits": audits, "evaluations": evaluations,
        "release_tracks": tracklist, "release_totals": prepared.get("release_totals", service._release_totals(tracklist)),
        "numbering_totals": prepared.get("numbering_totals", {}),
        "numbering_deferred": prepared.get("numbering_deferred", {}),
        "partial": prepared.get("partial", locals().get("automatic_partial", False)),
        "provenance": prepared.get("provenance", "independently_verified_partial" if locals().get("automatic_partial", False) else "independently_verified"),
        "interpretation": deepcopy(interpretation), "album_overrides": overrides,
        "source_fingerprint": fingerprint, "source_manifest": source_manifest,
        # Ephemeral evidence only, for same-run bit-identical duplicate albums.
        "_batch_common": deepcopy(common),
        "_batch_evaluation": deepcopy(locals().get("evaluation")),
        "_batch_genre_hint": locals().get("genre_hint"),
    }
