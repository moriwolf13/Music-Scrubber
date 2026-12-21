"""Plan descriptive, source-organized albums from immutable staged releases.

This planner is used both for preview and immediately before writing working
copies. It supplies no MusicBrainz IDs. The catalog planner owns canonical
recording IDs and independently mapped editions.
"""
from collections import Counter, defaultdict
from pathlib import Path
import re

import audio
import lookup
import review
import mixie_album_defaults as defaults
import mixie_versions as versions
import mixie_tag_sequence
import mixie_artwork
import mixie_cue
import mixie_delivery_context
import mixie_edition_labels
import mixie_recording_tags as recording_tags
import tag
from ingest import pairing


_SINGLE_SUFFIX = re.compile(r'\s*(?:\(single\)|[-–—]\s*single)\s*$', re.I)


class SourceReview(ValueError):
    """An actionable organizational or recording conflict, not a transport error."""


def confirmed_cue_tracks(cues, audits, manifest):
    approved = {}
    if not cues or not (Path(tag.script_folder) / '.mixie_state' / 'cue-confirmations').exists():
        return approved
    for path, cue in cues.items():
        accepted = lookup._accepted_recording(audits[path], independent=True)
        if not accepted or not isinstance(accepted.get('title'), str):
            continue
        title, credit = accepted['title'], review._credit(accepted)
        if (recording_tags.same_song_label(title, cue['title']) or not credit
                or not recording_tags._credit_agrees(cue['artist'], credit, accepted)):
            continue
        checked = recording_tags._audio_candidates(audits[path])
        if not checked or not checked[0] or any(
                row['status'] != 'verified' or row['recording_id'] != accepted['id'] for row in checked[0]):
            continue
        decision = mixie_cue.listening_record(path, cue, manifest, cue['title'], title)
        if mixie_cue.listening_confirmation(decision):
            approved[path] = decision
    return approved


def _bound_cue_conflict(cues, audits, album, *, reference='the supplied cue', confirmed=()):
    for path, cue in cues.items():
        if path in confirmed:
            continue
        record = lookup._accepted_recording(audits[path], independent=True)
        if not record:
            continue
        name, credit = record.get('title'), review._credit(record)
        if not isinstance(name, str) or not credit:
            continue
        named_edit = recording_tags._edit_labels(cue['title'], record, album)[1]
        track_artist = cue.get('artist')
        if ((not recording_tags.same_song_label(cue['title'], name) and not named_edit)
                or (track_artist and not recording_tags._credit_agrees(track_artist, credit, record))):
            credited = f" by {track_artist[:55]}" if track_artist else ''
            return (f"{path.name[:100]}: disc {cue['disc']}, track {cue['number']} in {reference} "
                    f"lists {cue['title'][:100]}{credited}. "
                    f"The fingerprint identifies {name[:100]} by {credit[:55]}.")
    return None


def named_sequence_conflict(album, audits, evaluations):
    """Explain a definite song conflict in a fully named edition without authorizing any tags."""
    from ingest import source_sequence

    if len(audits) < 3 or len(audits) != len(album['tracks']):
        return None
    local = {}
    for row in album['tracks']:
        path = Path(row['path']).resolve()
        key = mixie_cue.file_key(path.stem)
        values = [v for v in row.get('title') or () if isinstance(v,str) and v.strip()]
        if not key or key in local or (values and any(mixie_cue.name_key(v) != key for v in values)):
            return None
        local[key] = path
    by_path = {Path(a['path']).resolve():a for a in audits}
    supplied = {Path(row['path']).resolve(): row for row in album['tracks']}
    for report in evaluations:
        remote = report.get('tracklist') or ()
        if (report.get('errors') or len(remote) != len(local) or getattr(remote,'complete',True) is not True):
            continue
        tracks = {mixie_cue.name_key(r.get('title')):r for r in remote}
        if tracks.keys() != local.keys():
            continue
        rid = report.get('release_id')
        try:
            meta = lookup.get_release_metadata(rid)
        except (ValueError, KeyError, OSError, lookup.musicbrainzngs.MusicBrainzError):
            continue
        artist = meta.get('album_artist')
        if (not artist or meta.get('status') != 'Official' or meta.get('release_id') != rid
                or mixie_cue.name_key(meta.get('album')) != mixie_cue.name_key(album.get('album'))):
            continue
        # A release-level artist credit cannot establish the performer of an
        # individual song, particularly on compilations and guest tracks.
        claims = {path:{'disc':tracks[k]['disc'], 'number':tracks[k]['number'],
                        'title':tracks[k]['title']} for k,path in local.items()}
        anchors = 0
        live_labels = set()
        for key, path in local.items():
            chosen = lookup._accepted_recording(by_path[path],independent=True)
            if chosen and chosen.get('id') == tracks[key].get('recording_id'):
                anchors += 1
                if source_sequence.confirmed_live_label(supplied[path], by_path[path], tracks[key]):
                    live_labels.add(path)
        if anchors >= 2:
            problem = _bound_cue_conflict(claims, by_path, album.get('album') or '',
                                          reference='the matched catalog tracklist', confirmed=live_labels)
            if problem:
                return problem
    return None


def _source_labels(row, audit, cue):
    """Resolve duplicated text and fill blanks only with a matched cue or corroborated recording."""
    track = dict(row)
    repairs = {}
    accepted = lookup._accepted_recording(audit, independent=True) or {}
    for field in ('title', 'artist', 'album', 'album_artist'):
        previous = tuple(row.get(field) or ())
        values = [v.strip() for v in previous if isinstance(v,str) and v.strip()]
        distinct = {tag._normalize_label(v) for v in values}
        if len(distinct) == 1:
            value = values[0]
        elif not values and cue and field in ('title','artist','album'):
            value = cue[field]
        elif not values and field == 'title' and accepted.get('title') and (
                mixie_cue.name_key(accepted['title']) == mixie_cue.file_key(Path(row['path']).stem)):
            value = accepted['title']
        elif not values and field == 'artist':
            checked = recording_tags._audio_candidates(audit)
            records = [r['details'] for r in checked[0]] if checked and checked[0] and all(
                r['status'] == 'verified' for r in checked[0]) else []
            credits = {review._credit(r) for r in records}
            if len(credits) != 1 or not all(isinstance(v,str) and v for v in credits) or not all(
                    recording_tags.same_song_label(_single(track,'title'),r.get('title')) for r in records):
                continue
            value = credits.pop()
        elif not values:
            continue
        elif cue and field in ('artist','title') and accepted and (
                (field == 'title' and recording_tags.same_song_label(accepted.get('title'),cue['title']))
                or (field == 'artist' and tag._normalize_label(review._credit(accepted)) == tag._normalize_label(cue['artist']))
                ) and any(tag._normalize_label(v) == tag._normalize_label(cue[field]) for v in values):
            value = cue[field]
        else:
            # Distinct artist names can indicate a genuine collaboration. A single
            # matching element in this set does not authorize dropping the others.
            raise SourceReview(f"{Path(row['path']).name[:110]} has multiple distinct {field.replace('_',' ')} values: "
                               + ' / '.join(str(v)[:65] for v in values[:3]))
        if previous != (value,):
            track[field] = (value,)
            repairs[field] = {'path':Path(row['path']).resolve(), 'field':field, 'value':value,
                              'previous':previous, 'source':'source_album_labels', 'verified':False}
    return track, repairs


def _single(row, field):
    values = row.get(field) or ()
    if len(values) == 1 and isinstance(values[0], str):
        return values[0].strip() or None
    return None


def _unambiguous_local_art(album, root, official_id=None, *, missing_tracks=None):
    selected, missing = mixie_artwork.local_cover(album, root)
    if missing_tracks is not None:
        missing_tracks.extend(missing)
    if not selected and official_id and missing:
        try:
            ids = [official_id] if isinstance(official_id,str) else list(dict.fromkeys(official_id))
            if len(ids) > 3:
                return None
            first = None
            for rid in ids:
                remote = lookup.download_release_art(rid)
                if not remote:
                    return None
                data, mime = mixie_artwork.normalized_image(remote['data'])
                candidate = {'data':data, 'mime':mime, 'source':'Official release ' + rid}
                if first and not mixie_artwork._same_image(first,candidate):
                    return None
                first = first or candidate
            return first
        except (ValueError, OSError, RuntimeError, lookup.musicbrainzngs.MusicBrainzError):
            pass
    return selected


def _decoded(audit):
    evidence = audit.get('evidence') or {}
    try:
        audio._validated_fingerprint(evidence.get('fingerprint'))
    except (TypeError, ValueError):
        return False
    return True


def _recording_evidence(audit, title, artist, album, after_catalog):
    assessment = audit.get('assessment')
    if not isinstance(assessment, dict) or assessment.get('release_id'):
        raise SourceReview('Independent recording assessment is missing.')
    if audit.get('status') not in ('preliminary_match', 'needs_review', 'unidentified', 'lookup_unavailable'):
        raise SourceReview('Audio inspection did not succeed.')
    if assessment.get('status') not in ('verified', 'unidentified', 'needs_review', 'probable', 'conflicting'):
        raise SourceReview('Unrecognized recording assessment.')
    evidence = audit.get('evidence') or {}
    incomplete = (assessment.get('complete') is not True or bool(assessment.get('errors')) or
                  bool(evidence) and (evidence.get('complete') is not True or
                                     bool(evidence.get('errors')) or evidence.get('lookup_state') != 'complete'))
    if incomplete and not _decoded(audit):
        raise SourceReview('Provider evidence is incomplete and successful audio inspection is missing.')
    accepted = lookup._accepted_recording(audit, independent=True)
    if audit.get('status') == 'preliminary_match' and (not after_catalog or not accepted):
        raise SourceReview('Use the independent recording matches to check the named edition first.')
    if after_catalog and recording_tags.supported_spelling(audit, title, artist):
        return bool(accepted), False, None
    proof = recording_tags.supported_labels(audit, title, artist, album)
    if proof:
        if not after_catalog and (proof['title'] != title or proof['artist'] != artist):
            raise SourceReview('Check candidate editions before applying recording tag corrections.')
        return bool(accepted), bool(incomplete), proof
    records = [accepted] if accepted else []
    for candidate in assessment.get('candidates') or ():
        if not isinstance(candidate, dict):
            raise SourceReview('Invalid recording candidate.')
        if candidate.get('status') not in ('verified', 'probable'):
            continue
        if {'low_confidence', 'invalid_score', 'duration_conflict'}.intersection(candidate.get('reasons') or ()):
            continue
        details = candidate.get('details')
        if not isinstance(details, dict) or not str(details.get('title') or '').strip():
            raise SourceReview(f'{title}: a plausible recording is missing its identifying metadata.')
        records.append(details)
    # AcoustID can return an entirely different artist in the same result set.
    # Tell the listener which on-file identification is still plausible.
    def agrees(record):
        name = record.get('title') or ''
        credit = review._credit(record) or ''
        if recording_tags.guest_key(title,artist) == recording_tags.guest_key(name,credit):
            return True
        return (recording_tags.same_song_label(title, name) or lookup.normalize_title(name) == lookup.normalize_title(title)) and (
            tag._normalize_label(artist) == tag._normalize_label(credit) or tag.joint_credit_equivalent(artist, credit))
    if len(records) > 1 and any(agrees(record) for record in records):
        for record in records:
            credit = review._credit(record)
            if (credit and not agrees(record) and not tag.joint_credit_equivalent(artist, credit)
                    and tag._normalize_label(credit) != tag._normalize_label(artist)
                    and not recording_tags.same_song_label(title, record.get('title') or '')):
                raise SourceReview(f'{title}: fingerprints suggest both {artist} / {title} and '
                                   f'{credit} / {record["title"]}. Listen to choose the recording.')
    for record in records:
        catalog = record.get('title')
        equivalent = recording_tags.guest_key(title,artist) == recording_tags.guest_key(catalog,review._credit(record) or '')
        if not isinstance(catalog, str) or not (equivalent or lookup.normalize_title(catalog) == lookup.normalize_title(title)
                or recording_tags.same_song_label(catalog, title)):
            raise SourceReview(f'{title}: audio candidate identifies {catalog or "an unnamed recording"}.')
        version = lookup._material_recording_version(record)
        if version and version != lookup._material_recording_version({'title': title}):
            raise SourceReview(f'{title}: competing recording version ({", ".join(sorted(version))}).')
        credit = review._credit(record)
        if (credit and not equivalent and tag._normalize_label(credit) != tag._normalize_label(artist)
                and not tag.joint_credit_equivalent(artist, credit)):
            raise SourceReview(f'{title}: audio candidate credits {credit}.')
    return bool(accepted), bool(incomplete), None


def _display_artist(rows):
    value = defaults.album_artist(rows)
    if value:
        return value
    raise SourceReview('Album artist is ambiguous across the supplied track credits.')


def _number(row, field):
    values = row.get(field) or ()
    if not values:
        return None
    if len(values) != 1 or not re.fullmatch(r'[0-9]+(?:\s*/\s*[0-9]+)?', values[0].strip()):
        raise SourceReview(f'Invalid {field} on {Path(row["path"]).name}.')
    number = int(values[0].split('/')[0])
    if number < 1 or number > 1000:
        raise SourceReview(f'Invalid {field} on {Path(row["path"]).name}.')
    return number


def _totals(row, kind, *, allow_mixed=False):
    reported = row.get(kind + '_total') or ()
    if any(not re.fullmatch(r'[0-9]+', value.strip()) for value in reported):
        raise SourceReview(f'Invalid {kind} total on {Path(row["path"]).name}.')
    totals = (tag.get_track_totals if kind == 'track' else tag.get_disc_totals)(row)
    if (len(totals) > 1 and not allow_mixed) or any(not 1 <= n <= 1000 for n in totals):
        raise SourceReview(f'Conflicting {kind} totals on {Path(row["path"]).name}.')
    return totals


def _coverage(album, rows, decoded, *, catalog_single=False, supported_single=False):
    label = album['album']
    single = len(rows) == 1 and (catalog_single or bool(_SINGLE_SUFFIX.search(label)))
    named_single = single and lookup.normalize_title(_SINGLE_SUFFIX.sub('', label)) == lookup.normalize_title(_single(rows[0], 'title'))
    matched, counts, disc_sizes, disc_claims = {}, defaultdict(set), defaultdict(set), set()
    proposals = []
    repaired_counts = set()
    def number_change(row, field, value, rebase=False, local_total=False):
        change = {'path': Path(row['path']).resolve(), 'field': field, 'value': value,
                  'verified': False, 'source': 'coherent_source_album'}
        if local_total and tag._numbering_existing(row, field):
            change.update(source='complete_local_sequence', local_track_total=True,
                          previous=tag._numbering_existing(row, field),
                          numbering_snapshot={f:tag._numbering_existing(row,f) for f in tag._NUMBERING_FIELDS})
        elif rebase and tag._numbering_existing(row, field):
            change.update(source_single_rebase=True, previous=tag._numbering_existing(row, field),
                          numbering_snapshot={f: tag._numbering_existing(row, f) for f in tag._NUMBERING_FIELDS})
        proposals.append(change)
    for row in rows:
        disc = _number(row, 'disc_number') or 1
        disc_claims.update(_totals(row, 'disc'))
        if named_single and supported_single and disc == 1 and disc_claims <= {1}:
            # A corroborated eponymous single has one local slot. Preserve each
            # malformed/duplicated raw value in the checked replacement snapshot.
            number = 1
            for field in ('track_number', 'track_total'):
                if not tag._numbering_agrees(row, field, 1, {1}):
                    number_change(row, field, 1, True)
            totals = {1}
        else:
            number = _number(row, 'track_number')
            totals = _totals(row, 'track', allow_mixed=not single)
        if named_single or (single and number is None):
            if number != 1:
                number_change(row, 'track_number', 1, named_single)
            number = 1
        if number is None:
            filename = re.fullmatch(r'([0-9]{1,3})\s*[-.]\s*(.+)', Path(row['path']).stem)
            if filename and int(filename[1]) > 0 and lookup.normalize_title(filename[2]) == lookup.normalize_title(_single(row, 'title')):
                number = int(filename[1])
                number_change(row, 'track_number', number)
            elif len(rows) == 1 and decoded:
                number = 0  # internal unknown-position key; never written to a tag or filename
            else:
                raise SourceReview('Supplied track position is missing or ambiguous.')
        if single and (number != 1 or (totals and totals != {1} and not named_single)):
            raise SourceReview('The single label does not establish a safe local numbering change.')
        if (disc, number) in matched:
            raise SourceReview(f'More than one song claims disc {disc}, track {number}.')
        matched[disc, number] = Path(row['path']).resolve()
        counts[disc].add(number)
        disc_sizes[disc].update({1} if single else totals)
    if len(disc_claims) > 1:
        raise SourceReview('The supplied disc totals disagree.')
    if not disc_claims and set(counts) != set(range(1, max(counts) + 1)):
        raise SourceReview('The supplied discs do not establish the parent disc count.')
    if len(rows) == 2 and not any(disc_sizes.values()):
        raise SourceReview('Two supplied songs do not establish an EP or a parent track count. Confirm the release.')
    discs = next(iter(disc_claims), max(counts))
    if not 1 <= max(counts) <= discs <= 50:
        raise SourceReview('A supplied disc lies outside the stated disc count.')
    if discs > 1 and any(not row.get('disc_number') for row in rows):
        raise SourceReview('A multidisc delivery lacks a disc position.')
    sizes = {}
    per_disc = tag.complete_disc_sizes(rows)
    if per_disc:
        repaired_counts.update(per_disc)
        disc_sizes = {d: {n} for d, n in per_disc.items()}
    partial = set(counts) != set(range(1, discs + 1))
    for disc, numbers in counts.items():
        declared = disc_sizes[disc]
        contiguous = numbers == set(range(1, len(numbers) + 1))
        if len(declared) > 1 or declared and min(declared) < max(numbers):
            if not (decoded and contiguous and len(numbers) >= 3 and max(declared) <= len(numbers)):
                raise SourceReview(f'Disc {disc} positions and reported track totals disagree.')
            repaired_counts.add(disc)
            total = len(numbers)
        else:
            total = next(iter(declared), None)
        if total is None and contiguous and (len(rows) >= 3 or single):
            total = len(numbers)
        sizes[str(disc)] = total
        partial |= not contiguous or total != len(numbers)
    if len(rows) == 1 and not single:
        partial = True
        if sizes.get('1') == 1:
            # A local 1/1 on an unnamed release type cannot establish a parent edition.
            raise SourceReview('One supplied track claims a complete one-track parent album; confirm its release type.')
    if partial and not decoded:
        raise SourceReview('Partial release organization needs a successful audio inspection for each supplied track.')
    album_total = sum(sizes.values()) if len(sizes) == discs and all(sizes.values()) else None
    for row in rows:
        disc = _number(row, 'disc_number') or 1
        already_rebased = any(p['field'] == 'track_total' and p['path'] == Path(row['path']).resolve()
                              for p in proposals) if named_single and supported_single else False
        if disc in repaired_counts:
            size = sizes[str(disc)]
            if not tag._numbering_agrees(row,'track_total',size,{size}):
                number_change(row,'track_total',size,local_total=True)
        elif not already_rebased and sizes[str(disc)] and (not _totals(row, 'track') or named_single and _totals(row, 'track') != {1}):
            number_change(row, 'track_total', sizes[str(disc)], named_single)
        if discs > 1 and not _totals(row, 'disc'):
            number_change(row, 'disc_total', discs)
    return matched, partial, {'disc_total': discs, 'album_total': album_total, 'track_totals': sizes}, proposals


def _sequence_coverage(rows, cues, *, authority):
    matched, sizes, proposals = {}, {}, []
    discs = max(v['disc'] for v in cues.values())
    for row in rows:
        path = Path(row['path']).resolve()
        cue = cues[path]
        if (not (cue.get('printed_credit_verified') or mixie_delivery_context._source_title(_single(row, 'title') or '', cue['title'], (cue['disc'], cue['number'])))
                or not (cue.get('printed_credit_verified') or recording_tags._credit_agrees(_single(row, 'artist'),cue['artist'], {}))):
            raise SourceReview(f'{path.name[:120]} has tags that disagree with the verified tracklist title or performer.')
        disc, number, total = cue['disc'], cue['number'], cue['total']
        matched[disc, number] = path
        sizes[str(disc)] = total
        fields = {'track_number':number,'track_total':total}
        if discs > 1:
            fields.update(disc_number=disc, disc_total=discs)
        for field, value in fields.items():
            if not tag._numbering_agrees(row, field, value, {value}):
                change = {'path':path,'field':field,'value':value,'verified':False,'source':authority}
                if previous := tag._numbering_existing(row,field):
                    flag = 'cue_position' if authority == 'complete_source_cue' else 'edition_position'
                    change.update({flag:True}, previous=previous,
                                  numbering_snapshot={k:tag._numbering_existing(row,k) for k in tag._NUMBERING_FIELDS})
                proposals.append(change)
    return matched, False, {'disc_total':discs,'album_total':len(rows),'track_totals':sizes}, proposals


def propose_source_album(album, audits, source_manifest, fingerprint, asset_root, *, allow_preliminary=False, reasons=None, search_singles=None, edition_ids=None, selected_cover=None, match_recordings=False):
    """Return a source-bound plan, or provide a specific reason for manual review."""
    try:
        rows = album.get('tracks') or []
        if not rows or not isinstance(source_manifest, dict) or not source_manifest.get('provenance'):
            raise SourceReview('Managed source provenance is required.')
        by_path = {Path(a['path']).resolve(): a for a in audits if isinstance(a, dict) and a.get('path')}
        if len(by_path) != len(rows) or len(audits) != len(rows):
            raise SourceReview('Audio assessments must account for each source exactly once.')
        album_label = album.get('album') or ''
        name = tag._normalize_label(album_label)
        filing = None
        purchased = None
        loose = pairing.unfiled_single(album)
        local_single = False
        if not allow_preliminary and len(rows) == 1 and (
                loose or name in ('','unknown','unknown album','untitled') or
                name == tag._normalize_label(_single(rows[0], 'title') or '')):
            if isinstance((audits[0].get('evidence') or {}).get('matches'), list):
                raise SourceReview('Check the official single before assuming an unspecified parent release.')
        if allow_preliminary and len(rows) == 1:
            first = rows[0]
            if len(first.get('album') or ()) <= 1:
                filing = recording_tags.official_filing(by_path.get(Path(first['path']).resolve(), {}),
                    _single(first, 'title'), _single(first, 'artist'), '' if loose else album_label, search_singles)
                if filing is recording_tags.EMPTY_SINGLE_SEARCH:
                    filing = None
                    local_single = loose
        if allow_preliminary and len(rows) == 1 and edition_ids:
            audit = by_path[Path(rows[0]['path']).resolve()]
            accepted = lookup._accepted_recording(audit, independent=True) or {}
            if accepted and not recording_tags.same_song_label(_single(rows[0], 'title'), accepted.get('title')):
                purchased = mixie_delivery_context.identified_parent(album, audit, edition_ids)
            if not purchased:
                purchased = mixie_delivery_context.purchased_track(album, audit, edition_ids)
            if purchased and purchased[1]:
                filing = purchased[1]
        if filing:
            local_single = False
            album_label = filing['album'] if filing.get('parent') else filing['album'] + ' (Single)'
        elif not local_single and (loose or name in ('', 'unknown album', 'unknown', 'untitled')):
            raise SourceReview('The source does not identify a parent album.')
        cues = mixie_cue.album_tracks(album, source_manifest, asset_root) if len(rows) > 1 else {}
        pairs = versions.paired_tracks(rows) if allow_preliminary else {}
        supported_pairs = set()
        for row in rows:
            path = Path(row['path']).resolve()
            if path in pairs and path in by_path and versions.supported_pair(by_path[path], pairs[path], _single(row,'artist') or ''):
                supported_pairs.add(path)
        spellings = versions.verified_spellings(audits)
        heard = confirmed_cue_tracks(cues, by_path, source_manifest)
        corroborated = False
        if match_recordings:
            from ingest import album_match
            if cues or pairs or not allow_preliminary:
                return None
            aliases, editions = album_match.resolve(album, by_path)
            if not aliases:
                return None
        else:
            aliases, editions = {}, []
            if allow_preliminary and not (cues or pairs or purchased or filing) and edition_ids:
                from ingest import source_sequence
                aliases, editions = source_sequence.corroborate(album, by_path, edition_ids)
                corroborated = bool(aliases)
            if not aliases:
                aliases, editions = mixie_delivery_context.complete_album(album, by_path, edition_ids, cues, heard)
        complete_delivery = bool(aliases) and not match_recordings
        if not aliases:
            aliases, editions = mixie_edition_labels.edition_labels(album, by_path, edition_ids)
        local_sequence, sequence_date = False, None
        confirmed_labels = set()
        if not aliases and not cues and allow_preliminary:
            aliases, editions, sequence_date = mixie_tag_sequence.closest(
                album, by_path, edition_ids, confirmed_labels=confirmed_labels)
            local_sequence = bool(aliases)
        if cues and (conflict := _bound_cue_conflict(cues, by_path, album_label, confirmed=heard)):
            raise SourceReview(conflict)
        titles, checks, display_rows, changes, organized = {}, [], [], [], []
        preserved_credits = 0
        problems = []
        for row in rows:
            path = Path(row['path']).resolve()
            if path not in by_path:
                raise SourceReview(f'Audio assessment missing for {path.name}.')
            try:
                if versions.effective_title(row)[1]:
                    raise SourceReview(f'{path.name}: filename and title tag give different remaster years.')
                cue = cues.get(path)
                row, repairs = _source_labels(row, by_path[path], cue)
                if path in supported_pairs:
                    if pairs[path] != _single(row, 'title'):
                        repairs['title'] = dict(path=path, field='title', value=pairs[path],
                            previous=tuple(row.get('title') or ()), source='source_album_labels', verified=False)
                        row['title'] = (pairs[path],)
                organized.append(row)
                title, artist, label = (_single(row, k) for k in ('title', 'artist', 'album'))
                same_parent = label and tag._normalize_label(label) == name
                if label and len(rows) == 1 and (filing or _SINGLE_SUFFIX.search(label)):
                    same_parent = (tag._normalize_label(_SINGLE_SUFFIX.sub('', label)) ==
                                   tag._normalize_label(_SINGLE_SUFFIX.sub('', album['album'])))
                    if same_parent and not filing and _SINGLE_SUFFIX.search(label):
                        album_label = label
                parent_ok = same_parent if label else bool(filing)
                if loose and (local_single or filing):
                    parent_ok = True
                if not title or len(title) > 500 or not artist or not parent_ok:
                    missing = [f for f,v in (('title',title),('artist',artist),('album',label)) if not v]
                    reason = ('missing ' + ', '.join(missing) if missing else
                              f'album tag {label!r}; this staged album is {album["album"]!r}' if not same_parent else
                              'a title longer than 500 characters')
                    raise SourceReview(f'{path.name[:140]} has {reason}.')
                if path in heard:
                    if not recording_tags.same_song_label(title, cue['title']) or not recording_tags._credit_agrees(
                            artist, cue['artist'], {}):
                        raise SourceReview(f'{path.name}: source labels differ from the auditioned cue.')
                    check = False, False, None  # the listener attested to a title, not a recording ID
                elif purchased:
                    check = bool(filing and filing.get('parent')), False, purchased[0]
                    if not filing and _single(row,'album_artist') and _single(row,'album_artist') == artist and purchased[0]['artist'] != artist:
                        repairs['album_artist'] = {'path':path,'field':'album_artist','value':purchased[0]['artist'],
                            'previous':tuple(row['album_artist']),'source':'source_album_labels','verified':False}
                        row['album_artist'] = (purchased[0]['artist'],)
                elif path in aliases:
                    check = bool(lookup._accepted_recording(by_path[path], independent=True)), False, aliases[path]
                elif path in supported_pairs:
                    check = False, False, None
                elif path in confirmed_labels:
                    check = False, False, None
                elif (allow_preliminary and not cue and not row.get('local_release_id')
                      and recording_tags.supported_source_credit(
                          by_path[path], title, artist, _single(row, 'album_artist'))):
                    # Retain supplied text only. No independent identity or tag rewrite.
                    check = False, False, None
                    preserved_credits += 1
                else:
                    check = _recording_evidence(by_path[path], title, artist, label or album_label, allow_preliminary)
                checks.append(check)
                proof = check[2]
                if local_sequence:
                    for field in ('title','artist'):
                        previous = tuple(row.get(field) or ())
                        if previous != (proof[field],):
                            repairs[field] = {'path':path, 'field':field, 'value':proof[field],
                                'source':'source_album_labels', 'verified':False,
                                'previous':repairs.get(field, {}).get('previous',previous)}
                for change in recording_tags.corrections(row, None if local_sequence else proof):
                    if change['field'] in repairs:
                        repairs[change['field']]['value'] = change['value']
                    else:
                        changes.append(change)
                if not proof or proof['artist'] == artist:
                    canonical = versions.canonical_spelling(artist, spellings)
                    if canonical and canonical != artist:
                        repairs['artist'] = dict(path=path, field='artist', value=canonical,
                            previous=repairs.get('artist', {}).get('previous', tuple(row.get('artist') or ())),
                            source='source_album_labels', verified=False)
                        row['artist'] = (canonical,)
                titles[path] = proof['title'] if proof else title
                if local_single:
                    # This is a local filing label, never a catalog identity. Use the
                    # title that will actually be written and preserve version text.
                    base = pairing.SINGLE.sub('', titles[path]).strip()
                    album_label = f'{base} (Single)'
                    repairs['album'] = dict(path=path, field='album', value=album_label,
                        previous=tuple(rows[0].get('album') or ()), source='source_album_labels', verified=False)
                changes.extend(repairs.values())
                display_rows.append({**row, 'artist': (proof['artist'],)} if proof else row)
            except SourceReview as error:
                problems.append((path, str(error)))
        if problems:
            if reasons is not None:
                reasons.append(review.TrackReviewProblems(problems))
            return None
        rows = organized
        normalized = [lookup.normalize_title(v) for v in titles.values()]
        if not corroborated and len(set(normalized)) != len(rows):
            repeated = {label for label, count in Counter(normalized).items() if count > 1}
            if reasons is not None:
                reasons.append(review.TrackReviewProblems([
                    (path, f'{title} appears more than once. Check the copies and disc positions.')
                    for path, title in titles.items() if lookup.normalize_title(title) in repeated]))
            return None
        if not complete_delivery and len(rows) > 1 and any(re.search(r'\(single\)$', t) for t in normalized):
            raise SourceReview('Overlapping song titles or an extra single needs separate release assignment.')
        single_release = None
        if filing:
            disc, number = filing['position']
            matched = {(disc, number): Path(rows[0]['path']).resolve()}
            partial = len(filing['tracks']) > 1
            totals = {'disc_total': filing['disc_total'], 'album_total': len(filing['tracks']),
                      'track_totals': filing['track_totals']}
            numbering = {(str(disc),str(number)): next(iter(matched.values()))}
            proposals = tag.propose_release_numbering(numbering, filing['tracks'], allow_partial=partial,
                independently_verified=True, independently_verified_totals=True)
            single_release = filing['release_id']
        else:
            if (len(rows) == 1 and not local_single and checks[0][2] and not _SINGLE_SUFFIX.search(album['album'])
                    and _number(rows[0], 'track_number') in (1, None)
                    and _totals(rows[0], 'track') <= {1} and _number(rows[0], 'disc_number') in (1, None)
                    and _totals(rows[0], 'disc') <= {1}):
                single_release = recording_tags.official_single(checks[0][2], album['album'])
            if cues and all(_decoded(a) for a in audits):
                matched, partial, totals, proposals = _sequence_coverage(rows, cues, authority='complete_source_cue')
            elif aliases:
                counts = Counter(proof['slot'][0] for proof in aliases.values())
                sequence = {p:{'disc':v['slot'][0], 'number':v['slot'][1], 'total':counts[v['slot'][0]],
                               'title':v['printed_title'], 'artist':v['artist'],
                               'printed_credit_verified':v.get('printed_credit_verified',False)} for p,v in aliases.items()}
                matched, partial, totals, proposals = _sequence_coverage(rows, sequence, authority='complete_named_edition')
            else:
                matched, partial, totals, proposals = _coverage({**album,'album':album_label}, rows, all(_decoded(a) for a in audits),
                                                               catalog_single=bool(single_release),
                                                               supported_single=len(rows) == 1 and checks[0][0] and bool(checks[0][2]))
        if aliases and any(matched.get(proof['slot']) != path for path, proof in aliases.items()):
            raise SourceReview('The edition track order conflicts with the supplied sequence.')
        proposals.extend(changes)
        artist = filing['artist'] if filing else _display_artist(display_rows)
        artist = versions.canonical_spelling(artist, spellings)
        for row in rows:
            if filing:
                fields = {'album':album_label, 'album_artist':artist}
                if filing.get('parent') and filing.get('date'):
                    fields.update(tag.validate_manual_metadata({'date':filing['date']}))
                for field, value in fields.items():
                    previous = tuple(row.get(field) or ())
                    if previous != (value,):
                        proposals.append({'path': Path(row['path']).resolve(), 'field': field, 'value': value,
                                          'previous': previous, 'verified': False,
                                          'source': 'source_album_labels' if filing.get('parent') else 'official_single_filing'})
        album_defaults = {'album_artist':artist, 'genre':defaults.prevalent(rows, 'genre'),
                          'date':sequence_date or defaults.prevalent(rows, 'date')}
        if filing:
            album_defaults.pop('album_artist')
            if filing.get('date'):
                album_defaults.pop('date')
        for row in rows:
            for field, value in album_defaults.items():
                previous = tuple(row.get(field) or ())
                if value and previous != (value,) and not any(p['path'] == Path(row['path']).resolve()
                        and p['field'] == field for p in proposals):
                    proposals.append({'path':Path(row['path']).resolve(),'field':field,'value':value,
                        'previous':previous,'verified':False,'source':'source_album_labels'})
        missing = []
        artwork = selected_cover or _unambiguous_local_art(album, asset_root, single_release or editions, missing_tracks=missing)
        if not artwork or artwork.get('mime') not in ('image/jpeg', 'image/png') or not artwork.get('data'):
            if missing:
                raise SourceReview(f"Choose a front cover for {len(missing)} track(s) missing one: {', '.join(missing[:5])}.")
            raise SourceReview('Choose a readable front image for the album folder.')
    except SourceReview as error:
        if reasons is not None:
            reasons.append(review._reason_text(error, 512))
        return None
    return {
        'provenance': 'source_consistent', 'partial': partial, '_source_after_catalog': allow_preliminary,
        '_label_edition_ids':purchased[0]['named_releases'] if purchased else editions,
        'source_confidence': {'package': 'coherent', 'edition': 'source_partial' if partial else 'source_sequence',
                              'recordings': 'audio_supported_labels' if any(c['source'] == recording_tags.SOURCE for c in changes) else 'source_labels',
                              **({'cue_tracks':len(cues)} if cues else {}),
                              **({'printed_title_editions':editions} if editions else {}),
                              **({'tag_tracklist':True} if local_sequence else {}),
                              **({'paired_masters':len(supported_pairs)} if supported_pairs else {}),
                              **({'preserved_credits': preserved_credits} if preserved_credits else {}),
                              **({'whole_delivery_timing':True} if complete_delivery and not corroborated else {}),
                              **({'supplied_sequence': True,
                                  'timing_only': sum(p['timing_only'] for p in aliases.values())} if corroborated else {}),
                              **({'recording_sequence':True} if match_recordings else {}),
                              **({'purchased_track_edition':purchased[2]} if purchased else {}),
                              **({'listening_confirmations':[heard[p] for p in sorted(heard)]} if heard else {}),
                              'independent_anchors': sum(check[0] for check in checks),
                              **({('parent_release_id' if filing and filing.get('parent') else 'single_release_id'): single_release} if single_release else {}),
                              'provider_incomplete': any(check[1] for check in checks), 'supplied': len(rows)},
        'matched': matched, 'release_tracks': (filing['tracks'] if filing else
            [{'disc': d, 'number': n, 'title': titles[path]} for (d,n),path in sorted(matched.items())]),
        'release_totals': totals, 'proposals': proposals, 'identities': {}, 'audits': audits,
        'evaluations': [], 'compatible_ids': [], 'artwork': artwork, 'auto_album_fields': {},
        'manual_fields': {}, 'reviewed_decision': None, 'artwork_decision': None,
        'tag_edits': {'album': {}, 'tracks': {}}, 'numbering_totals': {}, 'numbering_deferred': {},
        'interpretation': None, 'album_overrides': {}, 'source_fingerprint': fingerprint,
        'source_manifest': source_manifest, '_batch_common': {'album_artist': artist, 'album': album_label},
    }
