"""Isolated native-workstation worker. Only structured progress and results cross into Qt."""
import base64
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock

_output_lock = Lock()

import mixie_events
import mixie_workstation as desk
from mixie_runlog import RunRecorder, ReviewTranscript


def send(kind, value):
    with _output_lock:
        sys.__stdout__.write(json.dumps({'type':kind, 'value':value}, ensure_ascii=False, default=str) + '\n')
        sys.__stdout__.flush()


class Output:
    def __init__(self, recorder=None):
        self.recorder = recorder
        self.buffer = ''

    def write(self, text):
        if self.recorder:
            self.recorder.write_text(desk.clean_output(text))
        self.buffer += text
        while '\n' in self.buffer:
            line, self.buffer = self.buffer.split('\n', 1)
            send('line', desk.clean_output(line))
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


def run_command(kind, discoveries=None, *, retest=False):
    recorder = RunRecorder(desk.ROOT, kind)
    send('transcript',recorder.text_path.name)
    choices = {}
    def event(data):
        if kind == 'backup' and data.get('type') == 'backup_choices':
            choices.update(data)
        recorder.write_event(data)
        send('event', data)
    env = dict(os.environ, MIXIE_GUI_REVIEW='1', MIXIE_VERBOSE='1', PYTHONUNBUFFERED='1', NO_COLOR='1')
    argv, answer = desk.child_command(kind)
    if discoveries is not None:
        if kind != 'ingest' or not discoveries:
            raise ValueError('Invalid device handoff.')
        argv = [sys.executable, '-u', '-B', str(desk.ROOT / 'mixie.py'), '--ingest-sync']
        answer = json.dumps(discoveries)
    # Use the regular CLI, including its locks and startup checks. Text and events have independent streams.
    from threading import Thread
    reader, writer = os.pipe()
    try:
        with os.fdopen(reader, encoding='utf-8') as events:
            env['MIXIE_EVENT_FD'] = str(writer)
            try:
                child = subprocess.Popen(argv, cwd=desk.ROOT, env=env, pass_fds=(writer,), stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, stdin=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
            finally:
                os.close(writer)
            def pump():
                for line in events:
                    try:
                        event(json.loads(line))
                    except (ValueError, TypeError):
                        continue
            thread = Thread(target=pump)
            thread.start()
            try:
                if answer:
                    child.stdin.write(answer)
                child.stdin.close()
                last_line = ''
                for line in child.stdout:
                    clean = desk.clean_output(line)
                    last_line = clean.strip() or last_line
                    recorder.write_text(clean)
                    send('line', clean.rstrip('\n'))
                code = child.wait()
            finally:
                child.stdout.close()
                thread.join()
            if kind == 'ingest' and retest and not code:
                import mixie_full_retest, mixie_retest_report, mixie_retest, mixie
                if mixie_full_retest.current():
                    with mixie_retest._engine_lock():
                        result = mixie_retest_report.report(mixie)
                    with redirect_stdout(Output(recorder)):
                        mixie_retest_report.display(result)
                    event(dict(type='retest_summary', counts=result['counts'], assets=len(result['archived_assets'])))
            if code:
                raise ValueError(f'MIXIE exited with code {code}. {last_line or "See the run transcript."}')
            result = {'message':'Finished', 'transcript':str(recorder.text_path)}
            if choices:
                result['missing'] = choices
            return result
    finally:
        recorder.close()


def queue():
    import mixie as service
    result = []
    with service.ingest_session():
        for issue in service.load_review_queue():
            paths = issue.get('tracks') or []
            if not paths or not issue.get('album'):
                continue
            folder = issue['import_name']
            album_dir = desk.ROOT / '.staging' / folder
            archived = service._archive_pending(issue)
            if not archived and (Path(folder).name != folder or album_dir.is_symlink() or not album_dir.is_dir()):
                continue
            details = issue.get('details') or {}
            missing = desk.recording_choices(issue)
            ready, problem = desk.apply_queue_state(issue)
            waiting = details.get('kind') == 'provider_unavailable' and not archived and not ready
            issue_id = desk.review_revision([folder, sorted(paths)])
            album = dict(album=issue['album'], tracks=[
                {'path': desk.ROOT/'.staging'/relative} for relative in paths])
            event_id = mixie_events.album_key(album)
            result.append(dict(id=issue_id, event_id=event_id, revision=desk.review_revision(issue),
                               name=mixie_events.display_album(album),
                               count=len(paths), choices=len(missing), ready=bool(ready and not missing and not archived),
                               blocked=problem, provider_waiting=waiting,
                               backup=archived, cleanup=details.get('phase') == 'source_cleanup', folder=folder, tracks=paths, reason=issue.get('reason') or '',
                               has_question=desk.has_review_question(issue), file_check=details.get('kind')=='library_file'
                               or 'album receipt no longer matches' in (issue.get('reason') or '')))
    return result


def execute(request):
    op = request['op']
    if op == 'retest_check':
        import mixie_retest_report as report
        result = report.quick_check()
        result['summary'] = report.check_summary(result)
        result['text'] = report.check_text(result)
        return result
    if op == 'retest_selected':
        import mixie_full_retest as full
        import mixie_retest as rt
        selection = request.get('selection')
        if request.get('confirmation') != rt.CONFIRM or not isinstance(selection, dict) or not selection:
            raise ValueError('Confirm a nonempty selection before starting a retest.')
        return {'session': full.prepare(selection=selection)['session']}
    if op in ('ingest','backup','quick','full','finalize','retest_preview','retest_prepare',
              'retest_preview_existing','retest_prepare_existing','retest_full_preview','retest_full_prepare','retest_full_restore','retest_results'):
        if op == 'ingest' and request.get('retest') and not request.get('discoveries'):
            return run_command(op, retest=True)
        return run_command(op, request.get("discoveries")) if "discoveries" in request else run_command(op)
    if op == 'storage':
        import mixie
        from backups import storage
        with mixie.ingest_session():
            return storage.action(request, lambda text: send('progress', text))
    if op == 'resolve_backups':
        import mixie
        from backups.retention import resolve
        with mixie.ingest_session(), redirect_stdout(Output()):
            resolve(request['token'], request['decision'])
        return 'Backup decisions verified'
    if op == 'queue':
        return queue()
    if op == 'history':
        name = request.get('name')
        if name:
            import re
            if not re.fullmatch(r'MIXIE_\w+_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}\.txt',name):
                raise ValueError('Unknown run transcript.')
            path = desk.ROOT / '.mixie_logs' / 'gui-runs' / name
            return ReviewTranscript(path,path.lstat()).read_text()
        return ReviewTranscript.for_review(desk.ROOT).read_text()
    # The selected identity and revision are rebound by the shared service under its ingest lock.
    selected = request['row']
    row = {'import_name':selected['folder'], 'tracks':selected['tracks'], 'album':selected['name']}
    if request.get('source_fingerprint'):
        row['source_fingerprint'] = request['source_fingerprint']
    revision = selected['revision']
    path = request.get('track')
    if path is not None and path not in row['tracks']:
        raise ValueError('Select a staged track from this album.')
    def action(name, **fields):
        return desk.review_action(row, name, fields.get('field'), fields.get('scope', path),
            fields.get('value'), None, fields.get('token'), revision=revision)
    if op == 'view':
        view, _ = action('desk-view')
        art = view.pop('cover_data', None)
        if art:
            view['image'] = base64.b64encode(art).decode('ascii')
        if selected['has_question']:
            view['question'], _ = action('get-question')
        return view
    operations = {'save':'form-edit','release':'edition-choose','map':'edition-map','group':'group-copies',
                  'preview':'preview-choice','confirm':'confirm-apply','ready':'queue-reviewed',
                  'unready':'unqueue-reviewed', 'batch_apply':'apply-queued','cover':'edit-choice',
                  'play':'play-selected','native':'native-tags','answer':'answer-question','check':'recheck-file','recheck':'recheck-album',
                  'retry_backup':'retry-backup'}
    name = operations[op]
    kwargs = dict(value=request.get('value'), token=request.get('token'))
    if op == 'cover':
        kwargs['field'] = 'cover'
    if op == 'map':
        release, position = kwargs['value']
        kwargs['value'] = (release, tuple(position))
    def log(message):
        record = ReviewTranscript.for_review(desk.ROOT)
        record.append_review(f"[Review] {row['album']} · {name} · {desk.clean_output(message).splitlines()[0]}\n")
    try:
        message, token = action(name, **kwargs)
    except (ValueError, RuntimeError, OSError) as exc:
        if op not in ('play','native'):
            log(str(exc))
        raise
    if op not in ('play','native'):
        log('Ready for confirmation' if op=='preview' else str(message))
    return dict(message=message, token=token)


def main():
    try:
        request = json.loads(sys.stdin.readline())
        with redirect_stdout(Output()), mixie_events.observe(lambda ev:send('event',ev)):
            result = execute(request)
        send('result', result)
    except Exception as exc:
        if hasattr(exc,'destination') and hasattr(exc,'incoming'):
            send('conflict', {'staged':exc.incoming, 'library':exc.destination})
        send('error', str(exc) or type(exc).__name__)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

