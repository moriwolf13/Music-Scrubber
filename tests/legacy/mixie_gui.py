"""Textual front end for MIXIE.

This module owns the interactive UI; the existing CLI and ingest code remain
separate. Long-running commands execute in fresh child processes so settings
are loaded once and the ingest lock/verified cleanup rules remain unchanged.
"""
from __future__ import annotations

from copy import deepcopy
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Thread
from time import monotonic

from rich.markup import escape
from rich.console import Group
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll, Container
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Checkbox, Footer, Header, Input, Label, RichLog, Static, Select, ProgressBar

import mixie_config as config
from mixie_runlog import ReviewTranscript, RunRecorder
from mixie_gui_presentation import render_album, format_album_report, _state

ROOT = Path(__file__).resolve().parent.parent
ANSI = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
THEME_ROLES = {
    'header': 'Header', 'accent': 'Accent',
    'gold': 'Progress & Duplicate Highlights',
    'success': 'Success', 'warning': 'Warning',
    'error': 'Error', 'muted': 'Muted Text',
}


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
        return [py, '-u', '-B', launcher], '5\n'
    if kind in ('retest_preview', 'retest_prepare',
                'retest_preview_existing', 'retest_prepare_existing'):
        script = ROOT / 'src' / 'mixie_retest.py'
        if script.is_symlink() or not script.is_file():
            raise ValueError('Retest recovery module is missing or unsafe.')
        flags = {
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


class Confirm(ModalScreen[bool]):
    """Explicit acknowledgment before changing active storage directories."""
    CSS = """
    Confirm { align: center middle; background: #000000 78%; }
    #confirm-box { width: 68; max-width: 92%; height: auto; padding: 2;
                   background: #080e18; border: solid #dcb150; }
    #confirm-title { margin-bottom: 1; color: #dcb150; text-style: bold; }
    #confirm-buttons { height: auto; margin-top: 2; align-horizontal: right; }
    #confirm-buttons Button { margin-left: 1; }
    """

    def __init__(self, message: str, *, title='CONFIRM STORAGE CHANGE', accept='Save paths') -> None:
        super().__init__()
        self.message = message
        self.title_text = title
        self.accept_text = accept

    def compose(self) -> ComposeResult:
        with Container(id='confirm-box'):
            yield Static(self.title_text, id='confirm-title')
            yield Static(escape(self.message))
            with Horizontal(id='confirm-buttons'):
                yield Button('Cancel', id='no')
                yield Button(self.accept_text, id='yes', variant='warning')

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == 'yes')


class Settings(Screen):
    CSS = """
    Settings { layout: vertical; background: #03070d; }
    #settings-scroll { height: 1fr; padding: 1 3; }
    #settings-scroll Label { margin: 1 0 0 0; color: #89a4b2; }
    #settings-scroll Input { margin: 0 0 1 0; background: #080f19;
                             color: #d2e5eb; border: solid #294553; }
    #settings-scroll Input:focus { border: solid #a47de3; }
    #settings-title, #settings-theme-title { color: #44e8f2; text-style: bold; margin: 1 0; }
    #settings-note { color: #dcb150; margin: 1 0 2 0; }
    #settings-colors { height: auto; }
    #settings-buttons { height: auto; margin: 0; padding: 1 3;
                        background: #080e18; border-top: solid #294553; }
    #settings-buttons Button { margin-right: 1; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.state = config.load()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with VerticalScroll(id='settings-scroll'):
            yield Static('SETTINGS', id='settings-title')
            yield Static('Paths must exist. Changing them never moves music or receipts. Restart after saving paths.', id='settings-note')
            yield Label('Inbox directory — paste or drag one folder')
            yield Input(value=self.state['inbox'], id='inbox')
            yield Label('Music Library directory — paste or drag one folder')
            yield Input(value=self.state['music_library'], id='library')
            yield Label('Post-ingest review prompt timeout (5–600 seconds)')
            yield Input(value=str(self.state['review_timeout_seconds']), id='timeout')
            yield Label('Preferred release region · US by default, XW for Worldwide')
            yield Input(value=self.state['release_region'], id='release-region', max_length=2)
            yield Label('Preferred edit for equivalent recordings')
            yield Select([('Explicit', 'explicit'), ('Clean', 'clean')], value=self.state['recording_edit'],
                         allow_blank=False, id='recording-edit')
            yield Static('THEME COLORS // #RRGGBB', id='settings-theme-title')
            with Vertical(id='settings-colors'):
                for key, label in THEME_ROLES.items():
                    yield Label(label)
                    yield Input(value=self.state['theme'][key], id=f'color-{key}')
        # Actions stay on screen even when the settings form is very long.
        with Horizontal(id='settings-buttons'):
            yield Button('Save Settings', id='save', variant='primary')
            yield Button('Restore Theme', id='reset-theme')
            yield Button('Back', id='back')
        yield Footer()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == 'back':
            self.app.pop_screen()
            return
        if action == 'reset-theme':
            for role, default in config.DEFAULT_THEME.items():
                self.query_one(f'#color-{role}', Input).value = default
            self.notify('Theme defaults loaded into editor. Save to apply.')
            return
        if action != 'save':
            return
        state = deepcopy(self.state)
        try:
            for key, input_id in (('inbox', 'inbox'), ('music_library', 'library')):
                entered = self.query_one(f'#{input_id}', Input).value.strip()
                state[key] = self.state[key] if entered == self.state[key] else config.parse_dropped_path(entered)
            timeout = self.query_one('#timeout', Input).value.strip()
            if not timeout.isdecimal():
                raise ValueError('Review timeout must be a whole number.')
            state['review_timeout_seconds'] = int(timeout)
            state['release_region'] = self.query_one('#release-region', Input).value.strip().upper()
            state['recording_edit'] = self.query_one('#recording-edit', Select).value
            state['theme'] = {role: self.query_one(f'#color-{role}', Input).value.strip()
                              for role in THEME_ROLES}
            config.validate(state)
        except (OSError, ValueError, UnicodeError) as error:
            self.notify(f'Settings unchanged: {error}', severity='error', timeout=8)
            return
        if state == self.state:
            self.notify('Nothing changed.')
            return
        paths_changed = any(state[key] != self.state[key] for key in ('inbox', 'music_library'))
        if paths_changed:
            self.app.push_screen(Confirm(
                'Existing files will remain at their previous locations. '
                'Historical absolute-path receipts will NOT be migrated. '
                'Do not start new imports until you restart MIXIE and check the destination.'
            ), lambda accepted: self._save(state, paths_changed) if accepted else None)
        else:
            self._save(state, paths_changed)

    def _save(self, state: dict, paths_changed: bool) -> None:
        try:
            config.save(state)
        except (OSError, ValueError) as error:
            self.notify(f'Settings unchanged: {error}', severity='error', timeout=8)
            return
        self.state = deepcopy(state)
        self.app.apply_palette(state['theme'])
        if paths_changed:
            self.app.restart_required = True
            self.app.set_busy(False)
            self.notify('Saved. Exit and relaunch MIXIE before further operations.', severity='warning', timeout=12)
        else:
            self.notify('Settings saved.', timeout=5)
        self.app.pop_screen()


class AdvancedReviews(Screen):
    """A native queue editor. Every write reloads the live queue under its lock."""
    CSS = """
    #reviews-panel { padding: 0 1; height: 1fr; }
    #review-detail { height: auto; min-height: 2; color: #dfb45e; }
    #review-controls, #review-nav { height: auto; }
    #review-controls Button, #review-nav Button { min-width: 9; width: 1fr; }
    #review-log { height: 1fr; min-height: 4; border: solid #584080; }
    #review-field, #review-scope { width: 1fr; }
    #review-selectors, #question-panel, #edition-panel, .question-actions { height: auto; }
    .question-actions Button { min-width: 9; width: 1fr; }

    """
    def compose(self):
        yield Header()
        with VerticalScroll(id='reviews-panel'):
            yield Select([], prompt='Select an album', id='review-album')
            yield Static('', id='review-detail', markup=False)
            with Vertical(id='edition-panel'):
                yield Select([], prompt='Candidate edition', id='edition-select')
                yield Input(placeholder='Or paste a MusicBrainz release ID or URL', id='edition-id')
                yield Button('Choose edition', id='edition-choose')
                yield Select([], prompt='Staged track', id='edition-source')
                yield Select([], prompt='Track on chosen edition', id='edition-target')
                yield Button('Map track', id='edition-map')
            with Vertical(id='question-panel'):
                yield Select([], prompt='Select your answer', id='question-answer')
                with Horizontal(classes='question-actions', id='question-file-row'):
                    yield Input(placeholder='Path to your cover image', id='question-file-path')
                    yield Button('Use file', id='question-file')
                with Horizontal(classes='question-actions'):
                    yield Button('Save answer', id='answer-question')
                    yield Button('Show evidence', id='question-evidence')
                    yield Button('Edit tags', id='question-edit')
                with Horizontal(classes='question-actions'):
                    yield Button('Play track', id='question-play')
                    yield Button('Play library', id='question-library')
                    yield Button('View cover', id='question-cover')
            with Horizontal(id='review-selectors'):
                yield Select([], prompt='Album or track', id='review-scope')
                yield Select([], prompt='Tag or cover', id='review-field')
            yield Input(placeholder='New tag value or cover image path', id='review-value')
            with Horizontal(id='review-controls'):
                yield Button('Save edit', id='edit-choice')
                yield Button('Preview', id='preview-choice')
                yield Button('Apply & verify album', id='apply-choice')
            yield RichLog(id='review-log', wrap=True, markup=False)
            with Horizontal(id='review-nav'):
                yield Button('Decide later', id='defer-choice')
                yield Button('Refresh', id='refresh-reviews')
                yield Button('Back', id='back')
        yield Footer()

    def __init__(self, selected=None):
        super().__init__()
        self.selected_key = (selected or {}).get('tracks')
        self.armed = None

    async def on_mount(self):
        self.rows = []
        self.token = None
        self.working = False
        self.set_question(None)
        await self.refresh_rows()

    async def refresh_rows(self):
        try:
            self.rows = await asyncio.to_thread(pending_reviews, include_reviewed=True)
        except (OSError, ValueError, UnicodeError) as error:
            self.rows = []
            self.notify(str(error), severity='error')
        box = self.query_one('#review-album', Select)
        box.set_options([(Text(str(r.get('album') or 'Unknown album') +
                               (' · approved' if r.get('review_status') == 'reviewed' else '')), i)
                         for i, r in enumerate(self.rows)])
        if self.rows:
            box.value = next((i for i,r in enumerate(self.rows) if r.get("tracks")==self.selected_key),0)
        else:
            self.query_one('#review-detail', Static).update('No staged reviews.')
        self.token = None

    def current(self):
        n = self.query_one('#review-album', Select).value
        return self.rows[n] if isinstance(n, int) and 0 <= n < len(self.rows) else None

    async def on_select_changed(self, event):
        import reviewing.decisions as ui
        if self.armed:
            self.reset_confirmation()
        if event.select.id == 'review-album':
            self.token = None
            self.reset_confirmation()
            self.query_one('#review-log', RichLog).clear()
            issue = self.current()
            self.set_question(None)
            self.query_one('#edition-id',Input).value = ''
            await self.edition_options(issue)
            if not issue:
                return
            self.query_one('#review-detail', Static).update(clean_output(str(issue.get('reason') or 'Review pending')))
            scope = self.query_one('#review-scope', Select)
            scope.set_options([('Album', '')] + [(Text(Path(p).name), p) for p in issue.get('tracks', [])])
            scope.value = ''
            self.fields('')
            if issue.get('has_question') or any(k in str(issue.get('reason','')).casefold() for k in ('cue','fingerprint identifies','decoded audio differs','cover','artwork')):
                try:
                    q, _ = await asyncio.to_thread(review_action,issue,'get-question',None,None,None,None,None)
                    if self.current() == issue:
                        self.set_question(q)
                except (OSError, ValueError, RuntimeError) as error:
                    self.query_one('#review-log',RichLog).write(Text(clean_output(str(error))))
        elif event.select.id == 'review-scope':
            self.fields(event.value)
        elif event.select.id == 'review-field':
            self.query_one('#review-value',Input).value = ''

    async def edition_options(self, issue):
        self.edition = None
        self.query_one('#edition-panel').display = bool(issue)
        if not issue:
            return
        try:
            data, _ = await asyncio.to_thread(review_action,issue,'edition-list',None,None,None,None,None)
            if self.current() != issue:
                return
            self.edition = data['selected']
            self.query_one('#edition-select',Select).set_options([(Text(clean_output(label)),key) for label,key in data['options']])
            self.query_one('#edition-source',Select).set_options([(Text(clean_output(label)),p) for label,p in data['sources']])
            self.query_one('#edition-target',Select).set_options([(Text(clean_output(label)),pos) for label,pos in data['targets']])
            for key in ('edition-source','edition-target','edition-map'):
                self.query_one('#'+key).display = bool(self.edition)
        except (ValueError,OSError,RuntimeError) as error:
            self.query_one('#review-log',RichLog).write(Text(clean_output(str(error))))

    def set_question(self, q):
        self.question = q
        self.query_one('#question-panel').display = bool(q)
        for name in ('review-selectors','review-value','review-controls'):
            self.query_one('#'+name).display = not bool(q)
        if not q:
            return
        self.query_one('#review-detail',Static).update(clean_output(q['prompt']))
        answer = self.query_one('#question-answer',Select)
        answer.set_options([(Text(clean_output(o['label'])),i) for i,o in enumerate(q['options'])])
        answer.clear()
        self.query_one('#question-play').display = bool(q['media'])
        self.query_one('#question-library').display = len(q['media']) > 1
        self.query_one('#question-file-row').display = q['kind'] == 'cover'
        self.query_one('#question-cover').display = q['kind'] == 'cover' and bool(q['options'])

    def reset_confirmation(self):
        self.armed = None
        self.query_one('#apply-choice', Button).label = 'Apply & verify album'

    def on_input_changed(self, event):
        if self.armed:
            self.reset_confirmation()

    def fields(self, scope):
        import reviewing.decisions as ui
        options = ui.TRACK_FIELDS if isinstance(scope, str) and scope else (*ui.ALBUM_FIELDS,('cover','Cover file'))
        field = self.query_one('#review-field', Select)
        field.set_options([(label,name) for name,label in options])
        field.value = options[0][0]

    async def on_button_pressed(self,event):
        action = event.button.id
        if self.working:
            return
        if action == 'back':
            self.app.pop_screen()
            return
        if action == 'refresh-reviews':
            await self.refresh_rows()
            return
        issue = self.current()
        if not issue:
            return
        if action == 'question-edit':
            self.set_question(None)
            self.query_one('#review-detail', Static).update(clean_output(str(issue.get('reason') or '')))
            return
        if action == 'defer-choice':
            n = self.query_one('#review-album',Select).value
            if n+1 < len(self.rows):
                self.query_one('#review-album',Select).value = n+1
            else:
                self.app.pop_screen()
            return
        field = self.query_one('#review-field',Select).value
        scope = self.query_one('#review-scope',Select).value
        value = self.query_one('#review-value',Input).value
        confirm = None
        if action != 'apply-choice':
            self.reset_confirmation()
        token_in = self.token
        if action == 'edition-choose':
            value = self.query_one('#edition-id',Input).value.strip() or self.query_one('#edition-select',Select).value
            if not isinstance(value,str):
                self.notify('Select an edition or paste its release ID.')
                return
        if action == 'edition-map':
            scope = self.query_one('#edition-source',Select).value
            target = self.query_one('#edition-target',Select).value
            if not self.edition or not isinstance(scope,str) or not isinstance(target,tuple):
                self.notify('Select both a staged track and an edition track.')
                return
            value = (self.edition,target)
        if action in ('answer-question','question-play','question-library','question-evidence','question-cover','question-file'):
            if not self.question:
                return
            token_in = self.question['token']
            value = self.query_one('#question-answer',Select).value
            if action == 'question-file':
                value = self.query_one('#question-file-path',Input).value
            if action in ('answer-question','question-cover') and not isinstance(value,int):
                self.notify('Select a displayed answer first.')
                return
        self.working = True
        try:
            if action == 'apply-choice':
                button = self.query_one('#apply-choice', Button)
                if self.armed is None:
                    if value.strip():
                        raise ValueError('Save the current tag edit before applying this album.')
                    _, self.armed = await asyncio.to_thread(review_action, issue, 'preview-choice', None, None, None, None, None)
                    button.label = 'Confirm?'
                    return
                action, token_in = 'confirm-apply', self.armed
                self.armed = None
                button.label = 'Verifying…'
                button.disabled = True
            result,token = await asyncio.to_thread(
                review_action, issue, action, field, scope, value, confirm, token_in)
            self.token = token
            log = self.query_one('#review-log',RichLog)
            log.clear()
            log.write(Text(result))
            self.reset_confirmation()
            if action == 'edit-choice':
                self.query_one('#review-value', Input).value = ''
            if action in ('answer-question','question-file'):
                self.set_question(None)
                self.query_one('#review-detail',Static).update(clean_output(result))
            if action in ('edition-choose','edition-map'):
                if self.current() == issue:
                    await self.edition_options(issue)
                    self.set_question(None)
            if action in ('confirm-apply','edition-choose','edition-map','edit-choice','answer-question'):
                self.app.record_review(issue['album'], action, str(result).splitlines()[0])
            if action == 'confirm-apply':
                await self.refresh_rows()
                self.app.refresh_review_count()
            self.notify('Preview ready.' if action == 'preview-choice' else result.splitlines()[0])
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            self.token = None
            self.query_one('#review-log',RichLog).write(Text(clean_output(str(error))))
            self.app.record_review(issue['album'], action, str(error), scope if isinstance(scope,str) else None)
            self.notify(str(error),severity='error')
        finally:
            self.working = False
            if action == 'confirm-apply':
                self.reset_confirmation()
                self.query_one('#apply-choice', Button).disabled = False


from mixie_workstation import review_action


from mixie_review_console import Reviews


class Retest(Screen):
    """Conservative preview and explicit user confirmation for a library reset."""
    CSS = """
    Retest { background: #03070d; }
    #retest-pane { padding: 1 3; }
    #retest-title { color: #44e8f2; text-style: bold; height: 2; }
    #retest-desc { color: #a3b9c7; height: auto; margin-bottom: 1; }
    #retest-log { height: 1fr; background: #060c15; border: solid #284957; }
    #retest-prompt { margin-top: 1; color: #dcb150; }
    #retest-confirm { border: solid #294553; background: #080f19; }
    #retest-actions { height: auto; margin-top: 1; }
    #retest-actions Button { margin-right: 1; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.verified = False
        self.running = False
        self._preview_library_copy = False

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Vertical(id='retest-pane'):
            yield Static('LIBRARY RETEST // SNAPSHOT · REPLAY', id='retest-title')
            yield Static('Verifies every current Music Library file, then makes a full ZIP in .backups/Library. '
                         'Preparation preserves your library and history, then starts a fresh import. '
                         'Default: use your original downloads already in Inbox. '
                         'Optional: copy tagged library albums into an empty Inbox for GUI-only testing. '
                         'Requires empty staging, no pending reviews, and enough free space.', id='retest-desc')
            yield Checkbox('Use tagged Library copies instead of existing Inbox originals',
                           id='library-copy', value=False)
            yield RichLog(id='retest-log', max_lines=600, auto_scroll=True, markup=False)
            yield Static('After a successful preview, type RESET FOR RETEST to enable preparation.', id='retest-prompt')
            yield Input(placeholder='RESET FOR RETEST', id='retest-confirm')
            with Horizontal(id='retest-actions'):
                yield Button('Verify / Preview', id='preview-retest', variant='primary')
                yield Button('Prepare Retest', id='prepare-retest', variant='warning', disabled=True)
                yield Button('Back', id='back')
        yield Footer()

    def _buttons(self):
        self.query_one('#preview-retest', Button).disabled = self.running
        self.query_one('#prepare-retest', Button).disabled = (self.running or not self.verified or
            self.query_one('#retest-confirm', Input).value != 'RESET FOR RETEST')
        self.query_one('#back', Button).disabled = self.running
        self.query_one('#library-copy', Checkbox).disabled = self.running

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id == 'library-copy':
            self.verified = False
            self._buttons()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == 'retest-confirm':
            self._buttons()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == 'back':
            if not self.running:
                self.app.pop_screen()
            return
        if event.button.id == 'preview-retest':
            if self.running or self.app.busy or self.app.restart_required:
                return
            self._preview_library_copy = self.query_one('#library-copy', Checkbox).value
            self.running = True
            self.verified = False
            self._buttons()
            self.query_one('#retest-log', RichLog).clear()
            self.query_one('#retest-log', RichLog).write('Verifying full library, recovery ZIP, and available storage...')
            self.run_worker(self._run_preview, thread=True, exclusive=True,
                            group='retest-preflight', exit_on_error=False)
            return
        if event.button.id == 'prepare-retest':
            if (self.running or not self.verified or self.app.busy or
                    self.query_one('#retest-confirm', Input).value != 'RESET FOR RETEST'):
                return
            self.app.pop_screen()
            self.app.start_job('retest_prepare' if self.query_one('#library-copy', Checkbox).value
                               else 'retest_prepare_existing')

    def _run_preview(self):
        try:
            argv, _ = child_command('retest_preview' if self._preview_library_copy
                                    else 'retest_preview_existing')
            result = subprocess.run(argv, cwd=ROOT, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding='utf-8', errors='replace',
                                    timeout=1800, check=False)
            self.app.call_from_thread(self._preview_result, result.returncode, result.stdout[-16000:])
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.app.call_from_thread(self._preview_result, 1, str(error))

    def _preview_result(self, code: int, output: str):
        self.running = False
        self.verified = code == 0 and 'LIBRARY RETEST // READY' in output
        log = self.query_one('#retest-log', RichLog)
        for line in clean_output(output).splitlines():
            log.write(line[:900])
        if not self.verified:
            log.write('RETEST NOT READY. No reset performed. Resolve the blocker above before retrying.')
        else:
            log.write('PREVIEW PASSED. To prepare, enter the exact confirmation phrase.')
        self._buttons()




class AlbumCard(Vertical):
    """One tappable album row with an optional live detail body.

    An album's display state is informational only. It cannot change receipts,
    review decisions or cleanup permissions.
    """
    def __init__(self, record: dict, key: str, index: int, palette: dict, *, expanded=True):
        super().__init__(classes='album-card')
        self.record = record
        self.album_key = key
        self.index = index
        self.palette = palette
        self.expanded = expanded
        self.show_all_tracks = False

    def _caption(self):
        label, tone = _state(self.record.get('state') or 'scanning')
        marks = {'success': '●', 'warning': '◆', 'error': '■', 'accent': '◌', 'muted': '○'}
        mark = marks.get(tone, '◌')
        tags = self.record.get('tags') or {}
        artist = clean_output(str(tags.get('album_artist') or '')).strip()
        name = clean_output(str(self.record.get('album') or 'Unknown album')).strip()
        title = f'{artist}  |  {name}' if artist and artist not in ('[mixed]', '(mixed)') else name
        position = self.record.get('number') or self.index
        total = self.record.get('total')
        prefix = f'ALBUM {position}/{total}' if total else f'ALBUM {position}'
        # Escape album text because Textual button labels parse Rich markup.
        return escape(f"{'▾' if self.expanded else '▸'}  {prefix}   {title[:160]}   {mark} {label}")

    def compose(self) -> ComposeResult:
        yield Button(self._caption(), id=f'album-toggle-{self.index}', classes='album-toggle')
        yield Static(Group(*render_album(self.record, self.palette, include_heading=False)),
                     id=f'album-body-{self.index}', classes='album-body')
        yield Button('Show all tracks', id=f'album-tracks-{self.index}', compact=True, classes='track-list-toggle')

    def on_mount(self):
        self.refresh_view()

    def refresh_view(self):
        if not self.is_mounted:
            return
        button = self.query_one(f'#album-toggle-{self.index}', Button)
        button.label = self._caption()
        label, tone = _state(self.record.get('state') or 'scanning')
        color = self.palette.get(tone, '#44e8f2')
        button.styles.color = color
        button.styles.border = ('solid', color)
        self.query_one(f'#album-body-{self.index}', Static).update(
            Group(*render_album(self.record, self.palette, include_heading=False, compact_tracks=not self.show_all_tracks)))
        self.query_one(f'#album-body-{self.index}', Static).display = self.expanded
        toggle = self.query_one(f'#album-tracks-{self.index}', Button)
        toggle.display = self.expanded and len(self.record.get('tracks') or ()) > 5
        toggle.label = 'Show active tracks' if self.show_all_tracks else 'Show all tracks'

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == f'album-tracks-{self.index}':
            event.stop()
            self.show_all_tracks = not self.show_all_tracks
            self.refresh_view()
            return
        if event.button.id != f'album-toggle-{self.index}':
            return
        event.stop()
        self.expanded = not self.expanded
        self.app.select_album(self.album_key)
        self.refresh_view()


class RunHistory(Screen):
    CSS = """
    #history-panel { height: 1fr; padding: 1; }
    #history-preview { height: 1fr; border: solid #584080; }
    #history-buttons { height: auto; }
    """
    def compose(self):
        yield Header()
        with Vertical(id='history-panel'):
            yield Select([], prompt='Select a saved run', id='history-file')
            yield Select([], prompt='Full run or album', id='history-album')
            yield RichLog(id='history-preview', markup=False, wrap=True)
            with Horizontal(id='history-buttons'):
                yield Button('Copy selection', id='history-copy')
                yield Button('Back', id='history-back')
        yield Footer()

    def on_mount(self):
        self.folder = ROOT/'.mixie_logs'/'gui-runs'
        self.raw, self.albums = '', {}
        if self.folder.resolve() != self.folder or not self.folder.is_dir():
            self.query_one('#history-preview',RichLog).write('No saved runs.')
            return
        self.files = {p.name:p for p in sorted(self.folder.glob('MIXIE_*.txt'),reverse=True)
                      if not p.is_symlink() and p.is_file() and p.stat().st_nlink == 1}
        box = self.query_one('#history-file',Select)
        box.set_options([(n,n) for n in self.files])

    def selection(self):
        key = self.query_one('#history-album',Select).value
        return self.raw if not isinstance(key,str) or key == '' else self.albums.get(key, ('', ''))[1]

    def update_preview(self):
        log = self.query_one('#history-preview',RichLog)
        log.clear()
        lines = self.selection().splitlines()
        if len(lines)>180:
            log.write('Showing the last 180 lines. Copy selection includes the full log.')
        for line in lines[-180:]:
            log.write(Text(clean_output(line)))

    def on_select_changed(self,event):
        if event.select.id == 'history-file' and isinstance(event.value,str):
            path = self.files[event.value]
            if path.is_symlink() or path.resolve().parent != self.folder:
                raise ValueError('Saved run location changed.')
            self.raw = path.read_text(encoding='utf-8',errors='replace')
            events = path.with_suffix('.events.jsonl')
            self.albums = {}
            active = None
            histories = {}
            if events.is_file() and not events.is_symlink():
                with events.open(encoding='utf-8') as f:
                    for line in f:
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(ev,dict):
                            continue
                        if ev.get('type')=='album_start':
                            active=ev.get('album_id')
                            if isinstance(active,str):
                                histories.setdefault(active,(str(ev.get('album','Album')),[]))
                        key=ev.get('album_id',active)
                        if key in histories and ev.get('type') != 'run_summary':
                            histories[key][1].append(line)
                self.albums={k:(name,''.join(lines)) for k,(name,lines) in histories.items()}
            box = self.query_one('#history-album',Select)
            box.set_options([('Full run','')]+[(Text(n),k) for k,(n,_) in self.albums.items()])
            box.value = ''
        self.update_preview()

    def on_button_pressed(self,event):
        if event.button.id == 'history-back':
            self.app.pop_screen()
        elif event.button.id == 'history-copy' and self.selection():
            self.app.copy_text(self.selection())


class IngestEvent(Message):
    def __init__(self,event):
        self.event = event
        super().__init__()


class ReviewWindow(Screen):
    CSS = """
    ReviewWindow { align: center middle; }
    #review-window-panel { width: 62; max-width: 100%; height: auto; padding: 1 2; border: round #77f3eb; }
    #review-window-panel Button { width: 100%; margin-top: 1; }
    """
    def compose(self):
        with Vertical(id='review-window-panel'):
            yield Static('MIXIE / Album Review', markup=False)
            yield Static('Opening the local Review window…', id='review-launch-status', markup=False)
            yield Button('Open Review window', id='launch-graphical', variant='primary')
            yield Button('Use terminal editor', id='launch-native')
            yield Button('Back', id='dismiss-review')

    def on_mount(self):
        self.launch_window()

    def launch_window(self):
        import webbrowser
        app = self.app
        try:
            if app.graphical_review is None:
                from mixie_review_web import Desk
                app.graphical_review = Desk(notify=app.web_review_note,
                    available=lambda: not app.busy and not app.restart_required and app.screen is self)
            url = app.graphical_review.url
        except OSError as error:
            self.query_one('#review-launch-status',Static).update('Could not open local Review: ' + str(error))
            return
        async def launch():
            try:
                launched = await asyncio.to_thread(webbrowser.open, url, new=1)
                message = ('Review is open in your browser. Keep MIXIE running while you edit.' if launched else
                           'No desktop browser opened. Choose the terminal editor below.')
            except (OSError, webbrowser.Error) as error:
                message = 'Browser launch failed: ' + str(error)
            if self.is_mounted:
                self.query_one('#review-launch-status',Static).update(message)
        self.run_worker(launch(), exclusive=True, group='open-browser')

    def on_button_pressed(self, event):
        event.stop()
        if event.button.id == 'launch-graphical':
            self.launch_window()
        elif event.button.id == 'launch-native':
            if self.app.review_in_progress():
                self.notify('Wait for the current Review action to finish.')
                return
            self.app.push_screen(Reviews())
        elif event.button.id == 'dismiss-review':
            self.app.action_go_home()


class MixieGUI(App):
    TITLE = 'M.I.X.I.E.'
    SUB_TITLE = 'OMNIWOLF  //  LIVE WORKSTATION'
    BINDINGS = [('ctrl+q', 'safe_exit', 'Exit'), ('escape', 'go_home', 'Back')]
    CSS = """
    /* OMNIWOLF single-stream workstation; no duplicated console panels. */
    Screen { background: #03070d; color: #d2e5eb; }
    Header { background: #080e18; color: #44e8f2; }
    Footer { background: #080e18; color: #819aa8; }
    #main { height: 1fr; }
    #sidebar { width: 27; min-width: 24; height: 1fr; background: #060b14;
               padding: 0 1; border-right: solid #2d2447; overflow-y: auto; }
    #nav-title { height: 1; color: #44e8f2; text-style: bold; }
    #sidebar Button { width: 100%; min-height: 2; height: 2;
                      margin: 0; padding: 0 1; border: none;
                      background: #060b14; color: #a3b9c7;
                      content-align: left middle; }
    #sidebar Button:focus { background: #4a306f; color: #ffffff; text-style: bold; }
    #sidebar Button:hover { background: #18253b; color: #44e8f2; }
    #sidebar Button:disabled { background: #060b14; color: #526777; }
    #sidebar #sync, #sidebar #quick, #sidebar #full { height: 1; min-height: 1; }
    #workspace { width: 1fr; padding: 1 2; background: #03070d; }
    #brand { text-style: bold; color: #44e8f2; height: 1; }
    #status { padding: 0 1; height: 3; border: solid #2f8491;
              background: #080f19; margin: 1 0; color: #d2e5eb; }
    #meters { height: auto; margin-bottom: 1; }
    #meters Static, #meters ProgressBar { height: 1; width: 100%; }
    #meters Bar { width: 1fr; color: #44e8f2; }
    #stream-title { color: #44e8f2; height: 1; text-style: bold; }
    #timeline { height: 1fr; border: solid #35274c; background: #060910;
                padding: 1 1; overflow-y: auto; }
    #prep-lines { height: auto; color: #76dce7; margin: 0 0 1 0; }
    #album-list { height: auto; }
    .album-card { height: auto; margin: 0 0 1 0; }
    .album-toggle { height: auto; min-height: 3; width: 100%; padding: 0 1;
                    background: #171425; border: solid #4b3972;
                    color: #44e8f2; content-align: left middle; }
    .album-toggle:focus { background: #38294d; }
    .album-toggle:hover { background: #2b2142; }
    .album-body { height: auto; padding: 1 1; background: #090b14;
                  border: solid #403052; }
    #finish-summary, #aux-output { height: auto; color: #b8ccda; }
    #stream-actions, #review-actions { height: auto; margin: 1 0 0 0; }
    #stream-actions Button, #review-actions Button { min-height: 3; height: 3;
        margin-right: 1; background: #1b1730; color: #65e4ee;
        border: solid #584080; }
    #review-now { color: #dfb45e; }
    #review-later { color: #b8ccda; }
    .section-title { color: #44e8f2; text-style: bold; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.busy = False
        self.restart_required = False
        self.active_operation = ''
        self.activity_lines = 0
        self.album_active = False
        self.mixie_palette = config.load()['theme']
        self.recorder = None
        self.graphical_review = None
        self._albums = {}       # full structured history, not a RichLog line limit
        self._current_album_id = None
        self._shown_album_id = None
        self._follow_live = True
        self._legacy_album_title = ''
        self._line_album_title = None
        self._line_album_id = None
        self._line_album_buffer = []
        self._album_cards = {}
        self._setup_messages = []
        self._summary_messages = []
        self._aux_lines = []
        self._album_position = (0, 0)
        self._card_serial = 0
        self._run_total = None
        self._scanned = set()
        self._step = ''
        self._waiting = None
        self._fingerprint_track = None

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Horizontal(id='main'):
            with Vertical(id='sidebar'):
                yield Static('OMNIWOLF  //  CONTROL', id='nav-title')
                yield Button('Auto-Ingest', id='ingest', variant='primary', compact=True)
                yield Button('Repair Library', id='repair', compact=True)
                yield Button('Sync (unavailable)', id='sync', disabled=True, compact=True)
                yield Button('Manual Review', id='review', compact=True)
                yield Button('Run history', id='history', compact=True)
                yield Button('Library Backup', id='backup', compact=True)
                yield Button('Retry backup / cleanup', id='finalize', compact=True)
                yield Button('Settings', id='settings', compact=True)
                yield Button('Quick Diagnostics', id='quick', compact=True)
                yield Button('Full Diagnostics', id='full', compact=True)
                yield Button('Library Retest', id='retest', compact=True)
                yield Button('Exit', id='exit', compact=True)
            with Vertical(id='workspace'):
                yield Static('AUTO-INGEST  //  LIVE WORKFLOW', id='brand')
                yield Static('STANDBY   //   No operation running', id='status')
                yield Static('Album activity', id='stream-title')
                with Vertical(id='meters'):
                    yield Static('',id='run-count',markup=False)
                    yield ProgressBar(show_eta=False,show_percentage=False,id='run-meter')
                    yield Static('',id='step-label',markup=False)
                    yield ProgressBar(show_eta=False,show_percentage=False,id='step-meter')
                with VerticalScroll(id='timeline'):
                    yield Static('Ready. Start ingest to inspect the Inbox.', id='prep-lines')
                    yield Vertical(id='album-list')
                    yield Static('', id='finish-summary')
                    yield Static('', id='aux-output')
                with Horizontal(id='stream-actions'):
                    yield Button('Follow Live', id='follow-live')
                    yield Button('Copy Album', id='copy-album')
                    yield Button('Copy Full Run', id='copy-run', variant='primary')
                    yield Button('Save Log', id='save-log')
                with Horizontal(id='review-actions'):
                    yield Button('Review Now', id='review-now', variant='warning')
                    yield Button('Later', id='review-later')

    def on_mount(self) -> None:
        self.apply_palette(self.mixie_palette)
        self.refresh_review_count()
        self.query_one('#meters').display = False
        self.set_interval(1, self._provider_clock)
        self.query_one('#review-actions', Horizontal).display = False

    def apply_palette(self, theme: dict) -> None:
        self.mixie_palette = dict(theme)
        try:
            self.query_one('#brand', Static).styles.color = theme['accent']
            self.query_one('#nav-title', Static).styles.color = theme['header']
            self.query_one('#stream-title', Static).styles.color = theme['accent']
            self.query_one('#status', Static).styles.border = ('solid', theme['accent'])
            self.query_one('#sidebar', Vertical).styles.border_right = ('solid', theme['header'])
        except Exception:
            # Initial composition may not yet be mounted.
            pass

    def refresh_review_count(self) -> None:
        try:
            count = len(pending_reviews())
            self.screen_stack[0].query_one('#review', Button).label = f'Manual Review ({count})'
        except (OSError, ValueError):
            self.screen_stack[0].query_one('#review', Button).label = 'Manual Review (?)'

    @staticmethod
    def _styled_lines(lines: list[str], palette: dict) -> Text:
        """Color status words without interpreting names or log text as markup."""
        out = Text()
        for index, line in enumerate(lines):
            if index:
                out.append('\n')
            color = (palette['success'] if '✓ COMPLETE' in line else
                     palette['warning'] if '◆' in line or 'deferred:' in line.lower() else
                     palette['accent'] if 'IN PROGRESS' in line else
                     palette['muted'])
            out.append(clean_output(line), style=color)
        return out

    def set_status(self, message: str) -> None:
        self.query_one('#status', Static).update(escape(clean_output(message)))

    def set_busy(self, value: bool) -> None:
        self.busy = value
        for button in self.query('#sidebar Button'):
            button.disabled = value or (self.restart_required and button.id not in ('exit', 'settings')) or button.id == 'sync'

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action in ('copy-run', 'copy-album', 'save-log', 'follow-live'):
            self._run_toolbar(action)
            return
        if action == 'review-now':
            if self.busy:
                self.notify('Ingest is still running.', severity='warning')
                return
            self.query_one('#review-actions', Horizontal).display = False
            self.open_album_review()
            return
        if action == 'review-later':
            self.query_one('#review-actions', Horizontal).display = False
            self.notify('Review deferred. Your pending queue remains safely staged.')
            return
        if action == 'exit':
            self.action_safe_exit()
            return
        if self.busy:
            self.notify('Operation running. Exit is locked until it completes.', severity='warning')
            return
        if self.restart_required and action not in ('settings', 'exit'):
            self.notify('Restart MIXIE before running operations with new folders.', severity='warning')
            return
        if action == 'settings':
            self.push_screen(Settings())
        elif action == 'review':
            self.open_album_review()
        elif action == 'history':
            self.push_screen(RunHistory())
        elif action == 'retest':
            self.push_screen(Retest())
        elif action in ('ingest', 'repair', 'backup', 'finalize', 'quick', 'full'):
            self.start_job(action)

    def review_in_progress(self):
        return self.graphical_review is not None and self.graphical_review.lock.locked()

    def open_album_review(self):
        if self.is_headless or not (os.environ.get('WAYLAND_DISPLAY') or os.environ.get('DISPLAY')):
            self.push_screen(Reviews())
            return
        self.push_screen(ReviewWindow())

    def web_review_note(self, album, action, result, path):
        self.call_from_thread(self.record_review, album, action, result, path)

    def record_review(self, album, action, result, path=None):
        text = ' · '.join(str(v) for v in (album, action, Path(path).name if path else '', result) if v)
        line = '[Review] ' + ' '.join(clean_output(text).split())[:1600] + '\n'
        try:
            if self.recorder is None:
                self.recorder = ReviewTranscript.for_review(ROOT)
            self.recorder.append_review(line)
        except (OSError, ValueError) as error:
            self.notify(f'Could not append the Review result to the transcript: {error}', severity='warning')
        self.refresh_review_count()

    def on_unmount(self):
        if self.graphical_review:
            self.graphical_review.close()

    def start_job(self, kind: str) -> None:
        if self.busy or self.restart_required:
            return
        try:
            argv, selection = child_command(kind)
        except ValueError as error:
            self.notify(str(error), severity='error')
            return
        try:
            recorder = RunRecorder(ROOT, kind)
        except (OSError, ValueError) as error:
            self.notify(f'Cannot start safely without a run transcript: {error}',
                        severity='error', timeout=9)
            return
        if self.recorder is not None:
            self.recorder.close()
        self.recorder = recorder
        self._albums = {}
        self._current_album_id = None
        self._shown_album_id = None
        self._follow_live = True
        self._legacy_album_title = ''
        self._line_album_title = None
        self._line_album_id = None
        self._line_album_buffer = []
        self.active_operation = kind
        self._run_total = None
        self._scanned.clear()
        self._waiting = self._fingerprint_track = None
        self.query_one('#meters').display = kind == 'ingest'
        if kind == 'ingest':
            self._run_progress()
            self._step_progress('Reading Inbox and staging')
        self.activity_lines = 0
        self._album_cards = {}
        self._setup_messages = []
        self._summary_messages = []
        self._aux_lines = []
        self._album_position = (0, 0)
        self._card_serial = 0
        self.query_one('#album-list', Vertical).remove_children()
        self.query_one('#prep-lines', Static).update('Preparing ingest…' if kind == 'ingest' else f'Running {kind}…')
        self.query_one('#finish-summary', Static).update('')
        self.query_one('#aux-output', Static).update('')
        self.query_one('#review-actions', Horizontal).display = False
        self.album_active = False
        self.set_status(f'{kind.upper()} running. Do not close MIXIE until finished.')
        self.set_busy(True)
        self.run_worker(lambda: self._run_command(argv, selection, recorder), thread=True,
                        exclusive=True, group='mixie-command', exit_on_error=False)

    def on_ingest_event(self, message: IngestEvent):
        self._consume_event(message.event)

    def _read_event_pipe(self, fd: int, recorder: RunRecorder) -> None:
        """Always drain telemetry, even if the GUI itself cannot render it."""
        try:
            with os.fdopen(fd, 'rb', buffering=0) as source:
                for raw in source:
                    if len(raw) > 2 * 1024 * 1024:
                        continue
                    try:
                        event = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if (not isinstance(event, dict) or event.get('v') != 1
                            or not isinstance(event.get('type'), str)):
                        continue
                    recorder.write_event(event)
                    try:
                        self.post_message(IngestEvent(event))
                    except RuntimeError:
                        # The event file still contains the complete delivery.
                        continue
        except OSError as error:
            recorder.event_error = str(error)

    def _run_command(self, argv: list[str], selection: str | None,
                     recorder: RunRecorder) -> None:
        process = None
        read_fd, write_fd = os.pipe()
        # The independent reader records complete frames before scheduling rendering.
        event_reader = None
        error = None
        try:
            env = dict(os.environ)
            env['PYTHONUNBUFFERED'] = '1'
            env['NO_COLOR'] = '1'
            env['MIXIE_EVENT_FD'] = str(write_fd)
            env['MIXIE_GUI_REVIEW'] = '1'
            if '--auto-ingest' in argv:
                env['MIXIE_VERBOSE'] = '1'  # Keep full per-operation text in the copyable run transcript.
            if Path(argv[-1]).name == 'run_isolated.py':
                env.setdefault('MIXIE_TEST_TIMEOUT','600')
            process = subprocess.Popen(argv, cwd=ROOT, env=env, pass_fds=(write_fd,),
                                       stdin=subprocess.PIPE if selection is not None else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding='utf-8', errors='replace', bufsize=1)
            os.close(write_fd)
            write_fd = -1
            event_reader = Thread(target=self._read_event_pipe, args=(read_fd, recorder),
                                  daemon=True, name='mixie-gui-events')
            event_reader.start()
            read_fd = -1
            if selection is not None:
                process.stdin.write(selection)
                process.stdin.close()
            for line in process.stdout:
                cleaned = clean_output(line)
                recorder.write_text(cleaned)
                try:
                    self.call_from_thread(self._consume_line, cleaned)
                except RuntimeError:
                    # Keep draining stdout even if the UI stops rendering.
                    pass
            result = process.wait()
            if event_reader is not None:
                event_reader.join(timeout=3)
            if recorder.text_error or recorder.event_error:
                error = ('Transcript capture failed: ' + str(recorder.text_error or recorder.event_error)
                         + '; inspect engine diagnostic logs.')
            self.call_from_thread(self._finish_job, result, error)
        except (OSError, ValueError, RuntimeError) as exc:
            if process is not None:
                # A GUI monitoring failure is not a request to kill ingest.
                if process.stdout is not None:
                    try:
                        for line in process.stdout:
                            recorder.write_text(clean_output(line))
                    except OSError:
                        pass
                process.wait()
            if event_reader is not None:
                event_reader.join(timeout=3)
            try:
                self.call_from_thread(self._finish_job, None, clean_output(str(exc)))
            except RuntimeError:
                pass
        finally:
            if write_fd >= 0:
                os.close(write_fd)
            if read_fd >= 0:
                os.close(read_fd)
            recorder.close()

    def _consume_line(self, line: str) -> None:
        """Use console text for setup/finalization and preserved copy-only detail.

        Structured events own live album state; stdout is never duplicated in
        the visible workspace. All original bytes were stored by RunRecorder.
        """
        for section in line.splitlines():
            if not section.strip():
                continue
            cleaned = section[:1200]
            self.activity_lines += 1
            stripped = cleaned.strip()
            if self.active_operation == 'ingest':
                if stripped.startswith('Checking and staging Inbox...'):
                    self._setup_messages = ['Scanning Inbox…  ◌ IN PROGRESS',
                                            'Staging album folders…  ◌ IN PROGRESS']
                elif stripped == 'Checking and staging Inbox complete':
                    self._setup_messages = ['Scanning Inbox…  ✓ COMPLETE',
                                            'Staging album folders…  ✓ COMPLETE']
                elif stripped.startswith('Attention:') or stripped.startswith('Workload:'):
                    if stripped not in self._setup_messages:
                        self._setup_messages.append(stripped)
                if self._setup_messages:
                    self.query_one('#prep-lines', Static).update(self._styled_lines(self._setup_messages, self.mixie_palette))
                if stripped == 'Archiving and finalizing verified albums complete':
                    self._summary_messages = ['Archiving & finalizing…  ✓ COMPLETED CHECK']
                elif stripped.startswith('Archiving and finalizing'):
                    self._step_progress('Verifying backups and cleaning completed deliveries')
                    self._summary_messages = ['Archiving & finalizing…  ◌ IN PROGRESS']
                elif stripped.startswith('Archive/cleanup deferred:'):
                    self._summary_messages.append('◆ ' + stripped)
                elif stripped.startswith('Review queue saved:'):
                    self._summary_messages.append('◆ ' + stripped)
                elif stripped.startswith(('Success:', 'Already verified:', 'Deferred:',
                                          'Errors:', 'Waiting for online provider:',
                                          'Library imports verified (archive pending):')):
                    self._summary_messages.append(stripped)
                if self._summary_messages:
                    self.query_one('#finish-summary', Static).update(self._styled_lines(self._summary_messages, self.mixie_palette))
            else:
                self._aux_lines.append(stripped)
                # Bound only what is visible; the complete original lives on disk.
                self._aux_lines = self._aux_lines[-180:]
                self.query_one('#aux-output', Static).update('\n'.join(self._aux_lines))
            match_pos = re.fullmatch(r'Album\s+(\d+)/(\d+)', stripped)
            if match_pos:
                self._album_position = (int(match_pos.group(1)), int(match_pos.group(2)))
                current = self._albums.get(self._current_album_id)
                if (current is not None and current.get('number') == self._album_position[0]
                        and not current.get('total')):
                    current['total'] = self._album_position[1]
                    card = self._album_cards.get(self._current_album_id)
                    if card is not None:
                        card.refresh_view()
                self._line_album_title = None
                self._line_album_id = None
                self._line_album_buffer = []
            match = re.search(r'M\.I\.X\.I\.E\.\s+Scanning:\s*(.+)$', cleaned)
            if match:
                title = match.group(1).strip()
                self._line_album_title = title
                self._line_album_id = next(
                    (key for key, record in reversed(list(self._albums.items()))
                     if record['album'] == title), None)
                self._line_album_buffer = []
                self._legacy_album_title = title
                self.album_active = True
            if self._line_album_title:
                if self._line_album_id in self._albums:
                    self._albums[self._line_album_id]['lines'].append(section)
                else:
                    self._line_album_buffer.append(section)
            if 'Review queue saved:' in cleaned or 'RESULTS  ' in cleaned:
                self.set_status(stripped[:180])

    @staticmethod
    def _track_name(track: dict) -> str:
        tags = track.get('tags') or {}
        return str(tags.get('title') or track.get('filename') or 'Unknown track')

    def _step_progress(self, label, done=0, total=None):
        self._step = clean_output(label)
        self.query_one('#step-label', Static).update(self._step)
        self.query_one('#step-meter', ProgressBar).update(total=total, progress=done)

    def _provider_clock(self):
        if self._waiting:
            name, since = self._waiting
            self.query_one('#step-label', Static).update(
                f'{self._step}   ·   Waiting for {name}   {int(monotonic()-since)}s')

    def _run_progress(self):
        done = len(self._scanned)
        active = self._albums.get(self._current_album_id, {})
        position = active.get('number', done)
        if self._run_total is None:
            label = 'Counting albums…'
        elif position:
            label = f'Album {position} of {self._run_total} · {done} finished'
        else:
            label = f'{self._run_total} albums to scan' if self._run_total else 'No albums to scan'
        self.query_one('#run-count', Static).update(label)
        self.query_one('#run-meter', ProgressBar).update(progress=done, total=self._run_total)

    def _consume_event(self, event: dict) -> None:
        kind = event['type']
        if kind == 'run_workload':
            self._run_total = event['total']
            self._run_progress()
            return
        if kind == 'provider':
            self._waiting = (event['name'], monotonic()) if event.get('waiting') else None
            self.query_one('#step-label', Static).update(self._step)
            self._provider_clock()
            return
        if kind == 'run_summary':
            self._waiting = None
            self._step_progress('Run finished', 1, 1)
            self._summary_messages = [
                f"Newly archived: {event['newly_archived']}   Previously imported: {event['previously_imported']}",
                f"Awaiting archive: {event.get('archive_pending', event['library_only'])}   Need review: {event['needs_review']}   Errors: {event['errors']}",
            ]
            self._summary_messages.extend(event.get('cleanup_problems', ()))
            for snapshot in event.get('library_snapshots', ()):
                self._summary_messages.append(f"Verified Music Library backup: {snapshot}")
            if event.get('approved'):
                self._summary_messages.append(f"Approved to apply: {event['approved']}")
            if 'purged' in event and 'awaiting_cleanup' in event:
                self._summary_messages.append(f"Deliveries cleaned: {event['purged']}   Awaiting cleanup: {event['awaiting_cleanup']}")
            if event.get('inbox_deferred'):
                self._summary_messages.append(f"Inbox deliveries deferred before scanning: {len(event['inbox_deferred'])}")
                self._summary_messages.extend(event['inbox_deferred'])
            if event.get('archive_or_staging_error'):
                self._summary_messages.append(str(event['archive_or_staging_error']))
            if 'artist_zips' in event:
                counts = event['artist_zips']
                self._summary_messages.append(f"Artist ZIP folders: {counts['Originals']} Originals, {counts['Library']} Library")
            self.query_one('#finish-summary', Static).update(self._styled_lines(self._summary_messages,self.mixie_palette))
            return
        if kind == 'album_start':
            key = event.get('album_id')
            if not isinstance(key, str) or not key:
                return
            if key in self._albums:
                record = self._albums[key]
                inventory = {r['id'] for r in event.get('tracks', ())}
                record['tracks'] = [r for r in record['tracks'] if r['id'] in inventory]
                self._current_album_id = key
                self._album_cards[key].refresh_view()
                return
            tracks = []
            for row in event.get('tracks') or []:
                if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                    continue
                tracks.append({**row, 'state': 'queued', 'changes': []})
            self._fingerprint_track = None
            self._step_progress('Scanning · '+str(event.get('album') or 'Album'))
            self._card_serial += 1
            number = self._card_serial
            observed_number, observed_total = self._album_position
            record = {
                'album': str(event.get('album') or 'Unknown album'),
                'tags': event.get('tags') or {}, 'tracks': tracks,
                'state': 'scanning', 'pass': '', 'stage': '', 'reason': '',
                'lines': [], 'number': number,
                'total': observed_total if observed_number == number else None,
            }
            thumb = event.get('cover_preview')
            if isinstance(thumb, str) and len(thumb) < 65536:
                import base64
                from reviewing.display import picture
                try:
                    record['cover'] = picture(base64.b64decode(thumb, validate=True), 20)
                except (OSError, ValueError):
                    pass
            self._albums[key] = record
            self._current_album_id = key
            self._run_progress()
            self.album_active = True
            if self._line_album_title == record['album'] and self._line_album_id is None:
                record['lines'].extend(self._line_album_buffer)
                self._line_album_buffer = []
                self._line_album_id = key
            self._legacy_album_title = ''
            if self._follow_live:
                self._shown_album_id = key
            card = AlbumCard(record, key, number, self.mixie_palette, expanded=True)
            self._album_cards[key] = card
            self.query_one('#album-list', Vertical).mount(card)
            if self._follow_live:
                self.call_after_refresh(self._scroll_live)
            return
        key = event.get('album_id') if kind == 'album_result' else self._current_album_id
        record = self._albums.get(key)
        if record is None:
            return
        record.setdefault('history', []).append(dict(event))
        if kind == 'file_progress':
            index, total = event['index'], event['total']
            for track in record['tracks']:
                if track['id'] == self._fingerprint_track:
                    track['state'] = 'fingerprinted'
                if track['id'] == event.get('id'):
                    track['state'] = 'scanning'
            self._fingerprint_track = event.get('id')
            record['active_track'] = event.get('id')
            self._step_progress(f"Fingerprinting track {index} of {total}  {event.get('filename', '')}",
                                index if event.get('finished') else index-1, total)
        elif kind == 'pass':
            self._step_progress(str(event.get('label') or 'Scanning'))
            record['pass'] = f"PASS {event.get('number', '?')}/4 — {event.get('label', '')}"
        elif kind == 'stage':
            stage = str(event.get('label') or '')
            if 'total' in event:
                stage += f"  {event.get('index')}/{event.get('total')}"
            record['stage'] = stage
            self._step_progress(stage, event.get('index', 0), event.get('total'))
        elif kind == 'duplicates_grouped':
            record.setdefault('duplicates', []).append(str(event.get('label', '')))
        elif kind == 'track_status':
            record['active_track'] = event.get('id')
            if event.get('total'):
                index, total = event['index'], event['total']
                self._step_progress(f"Scanning track {index} of {total}  {event.get('filename', '')}",
                                    index - int(event.get('state')=='scanning'), total)
            for track in record['tracks']:
                if track['id'] == event.get('id'):
                    track['state'] = event.get('state', 'queued')
                    for field in ('title', 'artist'):
                        if event.get(field):
                            track.setdefault('candidate', {})[field] = event[field]
                    break
        elif kind == 'tag_changes':
            for change in event.get('changes') or []:
                if not isinstance(change, dict):
                    continue
                match = [track for track in record['tracks']
                         if track['id'] == change.get('id')] if change.get('id') else [
                         track for track in record['tracks'] if track.get('filename') == change.get('filename')]
                if len(match) == 1:
                    match[0]['changes'].append({**change, 'status': event.get('status')})
                else:
                    record.setdefault('unassigned_changes', []).append({**change, 'status': event.get('status')})
        elif kind == 'album_plan':
            record['state'] = str(event.get('status') or record['state'])
            record['reason'] = str(event.get('reason') or '')
        elif kind == 'album_result':
            self._scanned.add(key)
            self._run_progress()
            if key == self._current_album_id:
                self._step_progress(_state(event.get('status'))[0], 1, 1)
            record['state'] = str(event.get('status') or record['state'])
            record['reason'] = str(event.get('reason') or '')
        if kind == 'album_result' and key in self._album_cards:
            # Completed/blocked albums become concise rows. Tap to inspect.
            self._album_cards[key].expanded = False
        if key in self._album_cards:
            # Edition counters can update dozens of times per second.
            if kind != 'stage' or 'total' not in event or event.get('index') in (1, event.get('total')) or event.get('index', 0) % 10 == 0:
                self._album_cards[key].refresh_view()
                if self._follow_live and kind == 'album_result':
                    self.call_after_refresh(self._scroll_live)

    def _render_album(self) -> None:
        card = self._album_cards.get(self._shown_album_id)
        if card is not None:
            card.refresh_view()

    def select_album(self, key: str) -> None:
        """Selection changes Copy Album target, not ingest progress."""
        if key in self._albums:
            self._shown_album_id = key
            self._follow_live = False

    def _scroll_live(self) -> None:
        if self._follow_live:
            self.query_one('#timeline', VerticalScroll).scroll_end(animate=False)

    def _run_toolbar(self, action: str) -> None:
        if action == 'follow-live':
            self._follow_live = True
            self._shown_album_id = self._current_album_id
            self._scroll_live()
            self.notify('Following the live album.')
            return
        if action == 'save-log':
            if self.recorder is None:
                self.notify('No run has been recorded yet.')
                return
            try:
                downloads = Path.home() / 'Downloads'
                if downloads.is_symlink() or not downloads.is_dir():
                    raise ValueError('Downloads is not a regular directory.')
                target = downloads / self.recorder.text_path.name
                contents = self.recorder.read_text()
                with target.open('x', encoding='utf-8', newline='') as output:
                    output.write(contents)
                self.notify(f'Log saved to {target}', timeout=10)
            except (OSError, ValueError) as exc:
                self.notify(f'Could not save log: {exc}', severity='error', timeout=10)
            return
        if action == 'copy-album':
            record = self._albums.get(self._shown_album_id)
            if not record:
                self.notify('No structured album report is available yet.')
                return
            text = self._format_album_report(record)
            if record.get('history'):
                text += '\n' + '\n'.join(json.dumps(e,ensure_ascii=False) for e in record['history'])
        else:
            if self.recorder is None:
                self.notify('No run has been recorded yet.')
                return
            try:
                text = self.recorder.read_text()
            except (OSError, ValueError) as exc:
                self.notify(f'Could not read transcript: {exc}', severity='error')
                return
        if not text:
            self.notify('Nothing has been recorded yet.')
            return
        self.copy_text(text)

    def copy_text(self, text):
        copied = False
        try:
            # SteamOS: native clipboard first; OSC 52 also works in supporting terminals.
            if os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-copy'):
                subprocess.run(['wl-copy'], input=text, text=True, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                copied = True
            elif os.environ.get('DISPLAY') and shutil.which('xclip'):
                subprocess.run(['xclip', '-selection', 'clipboard'], input=text, text=True,
                               check=True, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
                copied = True
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            self.copy_to_clipboard(text)
            copied = True if copied else None  # terminal OSC 52 cannot confirm acceptance
        except (OSError, RuntimeError):
            pass
        self.notify(('Copied text to clipboard.' if copied is True
                     else 'Clipboard copy requested; if your terminal blocks it, use Save Log.'),
                    timeout=8)

    @staticmethod
    def _format_album_report(record):
        return format_album_report(record)

    def _finish_job(self, returncode: int | None, error: str | None = None) -> None:
        self.set_busy(False)
        self._waiting = None
        if error is not None:
            self.set_status('Operation output interrupted; check child process and logs: ' + error)
            self.notify('Could not fully monitor the operation. Inspect MIXIE logs before retrying.', severity='error', timeout=12)
        else:
            state = 'finished' if returncode == 0 else f'exited with status {returncode}'
            self.set_status(f'{self.active_operation.upper()} {state}. Inspect activity and verification messages.')
            summary = self.query_one('#finish-summary', Static)
            summary.update(self._styled_lines(self._summary_messages + [f'Operation {state}.'], self.mixie_palette))
        # Never ask for terminal input in the GUI; give a mouse/touch handoff.
        self.refresh_review_count()
        if self.active_operation == 'ingest' and not self.restart_required:
            try:
                count = len(pending_reviews())
            except (OSError, ValueError, UnicodeError):
                count = 0
            if count:
                self.query_one('#review-actions', Horizontal).display = True
                self.notify(f'{count} album(s) need review. Choose Review Now or Later.',
                            severity='warning', timeout=12)


    def action_safe_exit(self) -> None:
        if self.busy or self.review_in_progress() or getattr(self.screen, 'working', False):
            self.notify('Wait for the current operation to finish before exiting.', severity='warning')
            return
        self.exit()

    def action_go_home(self) -> None:
        if self.review_in_progress() or getattr(self.screen, 'working', False) or not isinstance(
                self.screen, (Settings, Reviews, ReviewWindow, AdvancedReviews, Retest, RunHistory)):
            return
        if isinstance(self.screen, ReviewWindow) and self.graphical_review:
            self.graphical_review.close()
            self.graphical_review = None
        self.pop_screen()
        self.refresh_review_count()


def launch() -> None:
    from gui.window import launch as launch_workstation
    launch_workstation()
