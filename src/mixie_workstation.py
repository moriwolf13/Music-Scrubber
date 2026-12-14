"""Shared application operations for native Review and the compatibility adapter."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys


def review_revision(issue):
    return hashlib.sha256(json.dumps(issue, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()

def _queue_stamp(issue):
    return review_revision({key: value for key, value in issue.items() if key != 'apply_queue'})


def apply_queue_state(issue):
    """Only a deliberate mark for these exact choices belongs in Apply All."""
    marker = issue.get('apply_queue')
    if marker is None:
        # Honor approvals explicitly saved by earlier versions of Review.
        decision = issue.get('interpretation') or {}
        approved = (issue.get('review_status') == 'reviewed' and decision.get('user_approved') is True
                    and bool(issue.get('source_fingerprint'))
                    and decision.get('source_fingerprint') == issue['source_fingerprint'])
        return bool(approved and not issue.get('apply_problem')), issue.get('apply_problem') or ''
    if not isinstance(marker, dict) or not marker or marker.get('revision') != _queue_stamp(issue):
        return False, ''
    problem = marker.get('problem') or ''
    return not problem, problem


def recording_choices(issue):
    from mixie_review_display import resolved_recordings
    flagged = {r['path'] for r in (issue.get('details') or {}).get('tracks') or ()
               if r.get('review_reason') and r.get('path')}
    missing = flagged - resolved_recordings(issue)
    if issue.get('chosen_edition'):
        missing.update(set(issue['tracks']) - set((issue.get('interpretation') or {}).get('tracks') or {}))
    return missing


def has_review_question(issue):
    kind = (issue.get('details') or {}).get('kind')
    return kind in ('metadata_conflict', 'artwork_conflict') and not (
        issue.get('decisions') or issue.get('artwork_decision') or (issue.get('interpretation') or {}).get('user_approved'))


def _check_question(service, issue):
    if has_review_question(issue):
        import mixie_review_questions as questions
        if questions.question(service, issue):
            raise ValueError('Resolve the album question before adding it to Apply All.')


def _mark_reviewed(service, issue, issues, fingerprint):
    if not service.sort._is_sha256(fingerprint) or issue.get('source_fingerprint') not in (None, fingerprint):
        raise ValueError('Reopen this album to review its current staged files.')
    remaining = recording_choices(issue)
    if remaining:
        raise ValueError('Finish the recording choice for ' + Path(sorted(remaining)[0]).name + '.')
    _check_question(service, issue)
    # The mark records intent against the source seen in Review. Actual application
    # checks the bytes again before preparing any library or archive changes.
    issue['apply_queue'] = {'revision': _queue_stamp(issue), 'source_fingerprint': fingerprint}
    service.save_review_queue(issues)
    return 'Added to Apply All.', None


def _checked_review_source(service, selected, issue):
    fingerprint = service.review_fingerprint(issue)
    if any(row.get('source_fingerprint') not in (None, fingerprint) for row in (selected, issue)):
        raise ValueError('Source changed since review. Refresh and inspect the new evidence.')
    return fingerprint


ROOT = Path(__file__).resolve().parent.parent
ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
def clean_output(value: str) -> str:
    """Keep untrusted file and album names from entering terminal control mode."""
    value = ANSI.sub('', value.replace('\r', '\n'))
    return ''.join(char if char in '\t\n' or ord(char) >= 32 and ord(char) != 127 else '?' for char in value)


def pending_reviews(*, include_reviewed=False) -> list[dict]:
    """Read-only snapshot; the review engine remains the final authority."""
    queue = ROOT / '.needs_review.json'
    staging = ROOT / '.staging'
    if not queue.exists():
        return []
    if queue.is_symlink() or not queue.is_file() or queue.stat().st_nlink != 1:
        raise ValueError('Review queue must be a regular file.')
    stat = queue.stat()
    revision = (queue, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    cached, rows = getattr(pending_reviews, '_cache', (None, ()))
    if revision != cached:
        with queue.open(encoding='utf-8') as stream:
            document = json.load(stream)
        issues = document.get('issues') if isinstance(document, dict) else None
        if not isinstance(issues, list):
            raise ValueError('Unrecognized review queue format.')
        rows = []
        for item in issues:
            if not isinstance(item, dict):
                raise ValueError('Malformed review entry.')
            details = item.get('details') or {}
            if (item.get('status') == 'archive_pending' or
                    (isinstance(details, dict) and details.get('kind') == 'completion'
                     and str(item.get('reason','')).startswith('Library import verified; archive pending:'))):
                continue
            name = item.get('import_name')
            if isinstance(name, str) and name not in ('','.','..') and Path(name).name == name and chr(92) not in name:
                rows.append({'has_question':details.get('kind') in ('metadata_conflict','artwork_conflict'),
                             'has_file_check': details.get('kind') == 'library_file'
                                or 'album receipt no longer matches' in str(item.get('reason') or ''),
                             **{k:item[k] for k in ('import_name','album','tracks','status','reason',
                                                  'review_status','source_fingerprint') if k in item}})
        pending_reviews._cache = revision, rows
    result = [r for r in rows if (include_reviewed or r.get('review_status') != 'reviewed')
              and not (staging/r['import_name']).is_symlink() and (staging/r['import_name']).is_dir()]
    return result


def child_command(kind: str) -> tuple[list[str], str | None]:
    """Return a fixed argument vector; never inject paths or shell commands."""
    launcher = str(ROOT / 'mixie.py')
    py = sys.executable
    if kind == 'ingest':
        return [py, '-u', '-B', launcher, '--auto-ingest'], None
    if kind == 'finalize':
        return [py, '-u', '-B', launcher, '--finalize-verified', '--allow-source-cleanup'], None
    if kind == 'repair':
        return [py, '-u', '-B', launcher], '2\n'
    if kind == 'backup':
        return [py, '-u', '-B', launcher, '--backup-library'], None
    if kind in ('retest_full_preview','retest_full_prepare','retest_full_restore','retest_results','retest_preview', 'retest_prepare',
                'retest_preview_existing', 'retest_prepare_existing'):
        script = ROOT / 'src' / 'mixie_retest.py'
        if script.is_symlink() or not script.is_file():
            raise ValueError('Retest recovery module is missing or unsafe.')
        flags = {
            'retest_full_preview':['--preview-full-library'],
            'retest_full_prepare':['--prepare-full-library','RESET FOR RETEST'],
            'retest_full_restore':['--restore-full-library','RESTORE PREVIOUS LIBRARY'],
            'retest_results':['--retest-results'],
            'retest_preview': ['--preview-library'],
            'retest_prepare': ['--prepare-library', 'RESET FOR RETEST'],
            'retest_preview_existing': ['--preview-existing-inbox'],
            'retest_prepare_existing': ['--prepare-existing-inbox', 'RESET FOR RETEST'],
        }
        flag = flags[kind]
        return [py, '-u', '-B', str(script), *flag], None
    if kind in ('quick', 'full'):
        runner = ROOT / 'tests' / ('run_quick.py' if kind == 'quick' else 'run_isolated.py')
        if runner.is_symlink() or not runner.is_file():
            raise ValueError('Diagnostic runner missing or unsafe.')
        return [py, '-I', '-B', str(runner)], None
    raise ValueError('Unrecognized operation.')


def destination_state(service, decision):
    parent = service.sort.filing_directory(service.sort.music_library_folder, decision['album_artist'])
    name = service.sort.safe_path_part(decision['album']).casefold()
    if not parent.is_dir():
        return {}
    return {p.name:service.sort.file_manifest(p) for p in parent.iterdir()
            if p.name.casefold()==name or p.name.casefold().startswith(name+' [')}


def check_destinations(service, issue, decision, before):
    if not before:
        return []
    trial = dict(issue,interpretation=decision,source_fingerprint=decision['source_fingerprint'])
    retained = service.test_review_decision(trial, check_destinations=True)
    if before != destination_state(service,decision):
        raise ValueError('The library album changed during preview. Check its current contents again.')
    return retained or []


def review_action(selected, action, field, scope, value, confirmation, preview_token, *, revision=None):
    import mixie as service
    import mixie_review_ui as ui
    key = (selected.get('import_name'),sorted(selected.get('tracks') or ()))
    with service.ingest_session():
        issues = service.load_review_queue()
        matches = [r for r in issues if (r.get('import_name'), sorted(r.get('tracks') or ())) == key]
        if len(matches) != 1 or (service._archive_pending(matches[0]) != (action == 'retry-backup')):
            raise ValueError('This review has changed. Refresh the queue.')
        issue = matches[0]
        if action == 'desk-view' or revision is not None:
            current_revision = review_revision(issue)
            if revision is not None and current_revision != revision:
                raise ValueError('This album was edited in another window. Reload it before saving.')
        import mixie_manual_edition as editions
        if action == 'retry-backup':
            return _apply_verified(service, issue, issues, backup_only=True)
        if action == 'edition-list':
            draft = issue.get('interpretation') or {}
            chosen = issue.get('chosen_edition')
            tracks = draft.get('tracks',{})
            sources = []
            for path in issue['tracks']:
                title = (tracks.get(path) or {}).get('title')
                label = Path(path).name + (f' → {title}' if title else ' · unmapped')
                sources.append((label,path))
            return dict(options=[(editions.label(r),r['release_id']) for r in editions.candidates(issue)],
                        selected=chosen, sources=sources,
                        targets=[(f"{pos[0]}.{pos[1]}  {t['title']}",pos) for pos,t in editions.remote_rows(draft).items()] if chosen else []),None
        if action in ('queue-reviewed', 'unqueue-reviewed', 'apply-queued') and revision is None:
            raise ValueError('Reopen Review before changing the Apply All queue.')
        if action == 'queue-reviewed':
            return _mark_reviewed(service, issue, issues, value)
        if action == 'unqueue-reviewed':
            issue['apply_queue'] = {}
            service.save_review_queue(issues)
            return 'Removed from Apply All. Your choices are saved.', None
        if action == 'apply-queued':
            if not apply_queue_state(issue)[0]:
                raise ValueError('This album is no longer marked reviewed. Check its current choices.')
            try:
                _check_question(service, issue)
                fingerprint = _checked_review_source(service, selected, issue)
                pin = (issue.get('apply_queue') or {}).get('source_fingerprint', issue.get('source_fingerprint'))
                if pin != fingerprint:
                    raise ValueError('The staged files changed after you marked this album reviewed.')
                return _approval(service, ui, issue, issues, action, fingerprint, revision, confirmation, preview_token)
            except (ValueError, RuntimeError, OSError) as exc:
                # Finalization may already have advanced this album to backup pending.
                # Preserve the engine's latest state and keep the reason across restarts.
                latest = service.load_review_queue()
                current = next((r for r in latest if (r.get('import_name'), sorted(r.get('tracks') or ())) == key), None)
                if current is not None and not service._archive_pending(current):
                    current['apply_queue'] = {'revision': _queue_stamp(current), 'problem': str(exc) or type(exc).__name__}
                    service.save_review_queue(latest)
                raise
        fingerprint = _checked_review_source(service, selected, issue)
        if action in ('recheck-file','recheck-album'):
            if (action == 'recheck-file' and (issue.get('details') or {}).get('kind') != 'library_file'
                    and 'album receipt no longer matches' not in str(issue.get('reason') or '')):
                raise ValueError('Select an album with a library file verification problem.')
            stats = service.retry_pending_albums(selected_issue=issue, allow_source_cleanup=action=='recheck-album')
            if stats['verified']:
                remaining = next((r for r in service.load_review_queue() if r['import_name'] == issue['import_name']
                                  and set(r['tracks']) == set(issue['tracks'])), None)
                if remaining:
                    return remaining.get('reason') or 'Library verified. Album backup pending.', None
                return 'Library file verified. Archive status checked.' if action=='recheck-file' else 'Album verified and archived.', None
            if stats['protected']:
                return 'This album has saved edits. Use Apply & verify album to check the file with those edits.', None
            latest = next((r for r in service.load_review_queue() if r.get('import_name') == issue['import_name']
                           and set(r['tracks']) == set(issue['tracks'])), issue)
            return str(latest.get('reason') or 'File verification is still pending.'), None
        if action == 'group-copies':
            import mixie_fingerprint_copies as copies
            import mixie_staging as staging
            plan = staging.records().get(issue['import_name'])
            if not plan:
                raise ValueError('This folder has no album staging record. Run Auto-Ingest to organize it before grouping.')
            mapping = ui._view(service, issue)
            if set(mapping) != set(issue['tracks']):
                raise ValueError('The staged track list changed. Reopen Review.')
            album = {'album':issue['album'], 'organized':True, 'tracks':list(mapping.values())}
            related = [r for r in issues if r['import_name'] == issue['import_name']]
            if len(related) != 1:
                raise ValueError('Another review shares this staged folder. Resolve its delivery before regrouping.')
            pinned = staging._pinned_albums({issue['import_name']:plan}, related)
            # The current edition/field choices always belong to this exact inventory.
            inspected = copies.prepare(album, pinned, related, requested=True)
            count = len(issue['tracks']) - len(album['tracks'])
            if not count:
                for path, result in inspected.items():
                    if result.get('inspection_error'):
                        raise ValueError(f"Could not fingerprint {Path(path).name}: {result['inspection_error']}")
                raise ValueError('No equivalent copies were confirmed. Listen to the files sharing a track number '
                                 'and choose their correct numbers or release slots.')
            return f'Grouped {count} verified duplicate(s). {len(album["tracks"])} tracks remain.', None
        if action in ('console-view','desk-view'):
            import mixie_review_display as display
            model = display.model(service, issue)
            model['reset_draft'] = bool(issue.get('interpretation') or issue.get('chosen_edition'))
            if action == 'desk-view':
                model['revision'] = current_revision
                model['source_fingerprint'] = fingerprint
            return model, None
        if action=='form-edit':
            ui.save_choices(service,issue,issues,value)
            return 'Album edits saved.',None
        if action in ('play-selected','native-tags'):
            import mixie_review_display as display
            if scope not in issue.get('tracks',()):
                raise ValueError('Select a staged track.')
            _, path = service.review._source_path(scope)
            service.sort.validate_source_track(path,service.tag.staging_folder)
            if action=='native-tags':
                return display.native(path),None
            subprocess.Popen(['xdg-open',str(path)],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,start_new_session=True)
            return 'Playing '+path.name,None
        if action == 'edition-choose':
            return editions.choose(service,issue,issues,value), None
        if action == 'edition-map':
            return editions.choose(service,issue,issues,value[0],relative=scope,position=value[1]), None
        import mixie_review_questions as questions
        if action == 'get-question':
            return questions.question(service,issue), None
        question_actions = {'answer-question':'choose', 'question-play':'play', 'question-library':'play',
                            'question-cover':'view', 'question-evidence':'evidence', 'question-file':'file'}
        if action in question_actions:
            index = 1 if action == 'question-library' else 0 if action == 'question-play' else value
            return questions.respond(service,issue,preview_token,question_actions[action],index), None
        if action == 'edit-choice':
            if field == 'cover' and not scope:
                ui.save_artwork_file(service, issue, issues, Path(value).expanduser().absolute())
            else:
                ui.save_choice(service,issue,issues,field=field,value=value,relative=scope or None)
            return 'Edit saved. Preview the current choices before approval.',None
        if action == 'apply-choice':
            if confirmation != 'APPLY' or not ui.reviewed(issue) or not (issue.get('interpretation') or {}).get('user_approved'):
                raise ValueError('Select a saved approval and type APPLY to import.')
            return _apply_verified(service, issue, issues)
        if action not in ('preview-choice','approve-choice','mark-ready','confirm-apply'):
            raise ValueError('Unknown review action.')
        return _approval(service, ui, issue, issues, action, fingerprint, revision, confirmation, preview_token)


def _approval(service, ui, issue, issues, action, fingerprint, revision, confirmation, preview_token):
    if action == 'apply-queued':
        if recording_choices(issue):
            raise ValueError('A recording choice is still pending for this album.')
    elif revision is not None:
        import mixie_review_display as display
        view = display.model(service, issue)
        pending = [path for path,info in view['tracks'].items() if info['reason'] and not info['resolved']]
        if pending:
            path = pending[0]
            raise ValueError(f"{Path(path).name}: {view['tracks'][path]['reason']} "
                             + ('Choose its release slot.' if view['chosen'] else 'Choose the recording to continue.'))
    decision, plan = ui.prepare_approval(service, issue, interactive_preview=True)
    view = {'album':decision.get('album'),'album_artist':decision.get('album_artist'),
            'date':decision.get('date'),'genre':decision.get('genre'),
            'cover':issue.get('artwork_decision'),'tracks':decision['tracks'],
            'totals':plan['numbering_totals']}
    before = destination_state(service,decision)
    token = hashlib.sha256(json.dumps([fingerprint,view,decision,before],sort_keys=True,default=str).encode()).hexdigest()
    if action in ('preview-choice', 'apply-queued'):
        retained = check_destinations(service,issue,decision,before)
        if retained and action == 'apply-queued':
            raise ValueError('Existing library tags would be kept. Use Apply this album to review and confirm them.')
    if action == 'preview-choice':
        display = dict(view)
        if retained:
            display['retained_library_tags'] = retained
        if plan.get('numbering_totals') and all(t.get('disc_total') == 1 for t in plan['numbering_totals'].values()):
            display['disc_tags'] = 'Omitted for this single-disc release'
            display['tracks'] = {p:{k:v for k,v in t.items() if k != 'disc'} for p,t in decision['tracks'].items()}
            display['totals'] = {p:{k:v for k,v in t.items() if k != 'disc_total'} for p,t in plan['numbering_totals'].items()}
        return json.dumps(display,indent=2,ensure_ascii=False,default=str),token
    if action == 'approve-choice' and confirmation != 'APPROVE':
        raise ValueError('APPROVE requires the current preview.')
    if action not in ('mark-ready', 'apply-queued') and token != preview_token:
        raise ValueError('The preview changed. Check the current album and confirm again.')
    issue['interpretation'] = decision
    if not ui._finish(service,issue,issues):
        raise ValueError('The approval could not be saved. Refresh the queue.')
    if action in ('confirm-apply', 'apply-queued'):
        if action == 'apply-queued' and destination_state(service,decision) != before:
            raise ValueError('The library album changed during verification. Review its current contents.')
        return _apply_verified(service, issue, issues)
    return 'Approval saved. Apply when ready.',None



def _apply_verified(service, issue, issues, *, backup_only=False):
    notes = []
    verified = service.finalize_reviewed_album(issue, issues, allow_source_cleanup=True,
                                               backup_only=backup_only, report_cleanup=notes.append)
    if not verified:
        latest = next((row for row in service.load_review_queue()
                       if row['import_name'] == issue['import_name'] and set(row['tracks']) == set(issue['tracks'])), {})
        detail = latest.get('reason') or 'Library import or backup verification is still pending.'
        raise ValueError('Verification is pending. ' + str(detail))
    return ' '.join(['Library import and required archives verified.', *notes]), None
