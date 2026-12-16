"""MIXIE's native OMNIWOLF workstation. Start with mixie.py --gui."""
import json
from pathlib import Path
import sys

from PySide6.QtCore import QProcess, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QFormLayout,
    QColorDialog, QLineEdit, QMainWindow, QMenu, QMessageBox, QSpinBox, QStackedWidget, QToolButton, QVBoxLayout, QWidget)

import mixie_config as config
from gui.ingest import Ingest
from gui.review import Review
from gui.widgets import STYLE, box, button, dialog_text, label

ROOT = Path(__file__).resolve().parents[2]


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('MIXIE · OMNIWOLF workstation')
        self.colors = config.load()["theme"]
        self.process = None
        self.run_lines = []
        self.transcript = None
        self.exit_after = False
        shell, layout = box(False,'shell',8)
        self.setCentralWidget(shell)
        header, line = box(True,'head',7)
        line.addWidget(label('▏MIXIE','brand'))
        self.tabs = {}
        for title in ('Auto-Ingest','Review'):
            tab = button(title,lambda t=title:self.navigate(t))
            tab.setCheckable(True)
            self.tabs[title] = tab
            line.addWidget(tab)
        from gui.sync import SyncController
        self.sync = SyncController(self)
        line.addWidget(button('Sync', self.sync.request))
        line.addStretch()
        line.addWidget(label('OMNIWOLF','muted'))
        self.tools = QToolButton()
        self.tools.setText('Workstation ▾')
        self.tools.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.tools)
        for title,slot in (('Settings',self.settings),('Copy full run',self.copy_run),
                ('Backup Library',lambda:self.command('backup')),('Finish verified backups and cleanup',lambda:self.command('finalize')),
                ('Quick library check…',self.library_check),('Retest Music Library…',self.retest),
                ('Restore legacy retest…',self.restore_retest),('Library retest results',self.retest_results),
                ('Quick diagnostics',lambda:self.command('quick')),('Full diagnostics',lambda:self.command('full')),
                ('Repair Library · unavailable',None)):
            action = self.menu.addAction(title)
            if slot:
                action.triggered.connect(lambda _=False,fn=slot:fn())
            else:
                action.setEnabled(False)
        self.tools.setMenu(self.menu)
        line.addWidget(self.tools)
        layout.addWidget(header)
        self.stack = QStackedWidget()
        self.ingest = Ingest(self)
        self.review = Review(self)
        self.stack.addWidget(self.ingest)
        self.stack.addWidget(self.review)
        layout.addWidget(self.stack,1)
        self.notice = label('','message',True)
        self.notice.setVisible(False)
        layout.addWidget(self.notice)
        self.theme()
        self.navigate('Auto-Ingest')
        size = self.screen().availableGeometry()
        self.resize(min(1180,size.width()),min(760,size.height()))
        self.setMinimumSize(640,440)

    def theme(self):
        style = STYLE
        self.colors = config.load()['theme']
        for name,color in self.colors.items():
            style = style.replace('@'+name,color)
        self.setStyleSheet(style)

    def navigate(self, title):
        if self.process or self.review.batch_busy:
            return
        def show():
            for name,tab in self.tabs.items():
                tab.setChecked(name==title)
            self.stack.setCurrentWidget(self.review if title=='Review' else self.ingest)
            self.notice.hide()
            if title=='Review':
                self.review.load((self.review.row or {}).get('id'),self.review.current)
        if self.stack.currentWidget() is self.review and self.review.edits:
            self.review.save_then(show)
        else:
            show()

    def error(self,message):
        if self.stack.currentWidget() is self.review:
            self.review.disarm()
            self.review.status.setText(message)
        else:
            self.notice.setText(message)
            self.notice.show()

    def busy(self, busy):
        busy = busy or self.sync.dialog is not None
        self.tools.setDisabled(busy)
        for tab in self.tabs.values():
            tab.setDisabled(busy)
        self.ingest.start.setDisabled(busy)
        for widget in (self.review.scroller,self.review.scope,self.review.picker,self.review.batch,self.review.apply,
                       self.review.ready,self.review.save,self.review.retry_backup):
            widget.setDisabled(busy)
        if not busy and not self.review.batch_busy and self.review.model and self.review.current in self.review.model.get('tracks',{}):
            # Leave confirmation text/tokens intact; restore decision-specific eligibility.
            self.review.decisions()
        if not busy:
            self.review.batch.setEnabled(not self.review.batch_busy and any(r['ready'] for r in self.review.rows))

    def job(self,request,success,failed=None,progress=None):
        if self.process:
            return
        self.notice.hide()
        proc = QProcess(self)
        self.process = proc
        self.busy(True)
        self.packet = {}
        self.buffer = bytearray()
        self.errors = bytearray()
        op = request['op']
        feedback = {'queue':'Loading review queue…', 'view':'Opening album…', 'save':'Saving edits…',
                    'ready':'Adding to Apply All…', 'unready':'Removing from Apply All…',
                    'release':'Loading release tags…', 'map':'Updating track mapping…', 'group':'Checking copies…'}
        if op in feedback:
            self.review.status.setText(feedback[op])
        if op in ('confirm','preview','batch_apply','retry_backup','recheck','check'):
            self.review.backup.reset()
            from gui.progress import tint
            tint(self.review.progress,'accent')
            tint(self.review.meter,'accent')
            self.review.meter.setRange(0,0)
            self.review.progress.setText('Checking library destinations' if op=='preview' else 'Verifying')
        proc.setWorkingDirectory(str(ROOT))
        proc.setProgram(sys.executable)
        proc.setArguments(['-u','-B',str(ROOT/'src'/'mixie_native_worker.py')])
        def drain():
            chunk = proc.readAllStandardOutput().data()
            if b'\n' not in chunk:
                self.buffer.extend(chunk)
                return
            lines = chunk.split(b'\n')
            self.buffer.extend(lines[0])
            lines[0] = self.buffer
            self.buffer = bytearray(lines.pop())
            for raw in lines:
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                    kind,value = item['type'],item['value']
                    if kind in ('result','error'):
                        self.packet[kind] = value
                    elif kind == 'progress' and progress:
                        progress(value)
                    elif kind=='transcript':
                        if op != 'retest_results':
                            self.transcript = value
                    elif kind=='conflict':
                        self.review.remember_conflict(request['row'],value)
                    elif kind=='event':
                        if op in ('ingest','backup','finalize','retest_full_preview','retest_full_prepare',
                                  'retest_full_restore','retest_check','retest_selected'):
                            self.ingest.ingest_event(value)
                        elif op in ('confirm','preview','batch_apply','group','retry_backup','recheck','check'):
                            self.review.verify_event(value)
                    elif kind=='line' and (op in ('ingest','backup','quick','full','finalize') or op.startswith('retest_')):
                        self.run_lines.append(value)
                        if len(self.run_lines)>5000:
                            del self.run_lines[:1000]
                except (ValueError,KeyError,TypeError) as exc:
                    self.packet['error'] = 'Unreadable worker response · '+str(exc)
        def stderr():
            self.errors.extend(proc.readAllStandardError().data())
            del self.errors[:-8000]
        def finish(code=0,*_):
            if self.process is not proc:
                return
            drain()
            stderr()
            packet = self.packet
            error = packet.get('error')
            if not error and (code or 'result' not in packet):
                error = self.errors.decode('utf-8','replace').strip() or 'Worker stopped before reporting completion.'
            self.process = None
            self.busy(False)
            proc.deleteLater()
            if error:
                (failed or self.error)(error)
            else:
                success(packet['result'])
            if self.exit_after and not self.process and not self.review.batch_busy:
                QTimer.singleShot(0,self.close)
        def started():
            proc.write((json.dumps(request,ensure_ascii=False)+'\n').encode())
            proc.closeWriteChannel()
        proc.started.connect(started)
        proc.readyReadStandardOutput.connect(drain)
        proc.readyReadStandardError.connect(stderr)
        proc.finished.connect(finish)
        proc.errorOccurred.connect(lambda e:finish(1) if e==QProcess.ProcessError.FailedToStart else None)
        proc.start()

    def command(self,op, *, discoveries=None, retest=False):
        if self.process:
            return
        if self.stack.currentWidget() is self.review and self.review.edits:
            self.review.save_then(lambda:self.command(op, discoveries=discoveries, retest=retest))
            return
        if op!='ingest':
            prompt = ('Verify backups and clear completed deliveries from Inbox and staging?'
                      if op == 'finalize' else f'Run {op} now?')
            if QMessageBox.question(self,'Run operation',prompt)!=QMessageBox.StandardButton.Yes:
                return
        self.navigate('Auto-Ingest')
        if self.process:
            return
        self.ingest.reset()
        activity = 'Checking device discoveries' if discoveries else 'Checking inbox & staging'
        self.ingest.album.setText(activity if op=='ingest' else op.capitalize())
        self.ingest.step('Starting')
        self.run_lines.clear()
        self.transcript = None
        def done(result):
            self.transcript = result['transcript']
            self.ingest.finish(None)
            if op!='ingest':
                self.ingest.phase.setText(result['message'])
                if result.get('missing'):
                    self.missing_albums(result['missing'])
                else:
                    self.show_run()
        def failed(error):
            self.ingest.finish(error)
            self.error(error)
        request = {'op':op}
        if retest:
            request['retest'] = True
        if discoveries:
            request['discoveries'] = discoveries
        self.job(request,done,failed)

    def run_text(self,fn):
        if self.process:
            if self.transcript:
                import re
                from mixie_runlog import ReviewTranscript
                name = Path(self.transcript).name
                if re.fullmatch(r'MIXIE_\w+_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}\.txt',name):
                    path = ROOT/'.mixie_logs'/'gui-runs'/name
                    try:
                        fn(ReviewTranscript(path,path.lstat()).read_text())
                        return
                    except (OSError,ValueError) as error:
                        self.error(str(error))
                        return
            fn('\n'.join(self.run_lines))
        else:
            self.job({'op':'history','name':Path(self.transcript).name if self.transcript else None},fn)

    def copy_run(self):
        def copy(text):
            QApplication.clipboard().setText(text)
            self.notice.setText('Run transcript copied.')
            self.notice.show()
        self.run_text(copy)

    def show_run(self):
        self.run_text(lambda text:dialog_text(self,'MIXIE · run transcript',text))

    def library_check(self):
        if self.stack.currentWidget() is self.review and self.review.edits:
            self.review.save_then(self.library_check)
            return
        self.navigate('Auto-Ingest')
        self.ingest.reset()
        self.ingest.album.setText('Quick library check')
        self.ingest.step('Checking local files and album ZIPs')
        self.job({'op':'retest_check'}, self.library_checked, self.retest_error)

    def library_checked(self, result):
        from PySide6.QtWidgets import QHeaderView, QTreeWidget, QTreeWidgetItem
        self.ingest.finish(None)
        self.ingest.album.setText('Quick library check')
        self.ingest.detail.setText(result['summary'])
        dlg = QDialog(self)
        dlg.setWindowTitle('Quick library check')
        layout = QVBoxLayout(dlg)
        layout.addWidget(label(result['summary'], 'sub', True))
        layout.addWidget(label('Unchanged albums match their verified import and ZIP. '
                               'This offline check leaves your music and review queue in place.', wrap=True))
        search = QLineEdit()
        search.setPlaceholderText('Filter by artist, album or status')
        layout.addWidget(search)
        table = QTreeWidget()
        table.setRootIsDecorated(False)
        table.setStyleSheet('QTreeWidget::indicator { width: 16px; height: 16px; }'
                            'QTreeWidget::indicator:unchecked { border: 1px solid #939cb2; border-radius: 3px; }')
        table.setHeaderLabels(['Artist / Album', 'Tracks', 'Check'])
        table.header().setStretchLastSection(False)
        table.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2):
            table.header().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        choices = []
        for row in sorted(result['albums'], key=lambda a: a['status'] == 'Unchanged'):
            item = QTreeWidgetItem(table, [row['name'], str(row['tracks']), row['status']])
            item.setToolTip(0, row['name'])
            if row.get('extra'):
                item.setToolTip(2, 'No direct import mapping\n' + '\n'.join(row['extra']))
            if row['key']:
                item.setCheckState(0, Qt.CheckState.Unchecked)
                choices.append((row, item))
        for field, status in (('missing', 'Backup only'), ('outside', 'Loose track')):
            for name in result[field]:
                QTreeWidgetItem(table, [name, '', status])
        layout.addWidget(table, 1)
        def filter_rows(text):
            for i in range(table.topLevelItemCount()):
                row = table.topLevelItem(i)
                row.setHidden(text.casefold() not in (row.text(0)+' '+row.text(2)).casefold())
        search.textChanged.connect(filter_rows)
        layout.addWidget(label('To run Auto-Ingest, check whole albums and type RESET FOR RETEST. '
                               'MIXIE will back up and copy only those albums into an empty Inbox.', wrap=True))
        line, buttons = box(True)
        buttons.addWidget(button('Copy results', lambda: QApplication.clipboard().setText(result['text'])))
        entry = QLineEdit()
        entry.setPlaceholderText('RESET FOR RETEST')
        buttons.addWidget(entry, 1)
        go = button('Retest selected', dlg.accept, 'primary')
        go.setAutoDefault(False)
        buttons.addWidget(go)
        buttons.addWidget(button('Close', dlg.reject))
        layout.addWidget(line)
        def selection():
            return {row['name']: row['key'] for row, item in choices
                    if item.checkState(0) == Qt.CheckState.Checked}
        def update():
            count = len(selection())
            go.setText(f'Retest selected ({count})')
            go.setEnabled(bool(count) and entry.text() == 'RESET FOR RETEST')
        table.itemChanged.connect(update)
        entry.textChanged.connect(update)
        update()
        dlg.resize(740, 470)
        if dlg.exec() and go.isEnabled():
            self.ingest.reset()
            self.ingest.album.setText('Preparing selected albums')
            self.job({'op':'retest_selected', 'selection':selection(), 'confirmation':entry.text()},
                     lambda _:self.command('ingest', retest=True), self.retest_error)

    def retest(self):
        if self.stack.currentWidget() is self.review and self.review.edits:
            self.review.save_then(self.retest)
            return
        self.navigate('Auto-Ingest')
        self.ingest.reset()
        self.ingest.album.setText('Retest Music Library')
        self.ingest.step('Checking library inventory')
        def previewed(result):
            self.transcript = result['transcript']
            def ask(text):
                from PySide6.QtWidgets import QPlainTextEdit
                dlg = QDialog(self)
                dlg.setWindowTitle('Retest Music Library')
                layout = QVBoxLayout(dlg)
                preview = QPlainTextEdit()
                preview.setReadOnly(True)
                preview.setPlainText(text)
                layout.addWidget(preview)
                layout.addWidget(label('Type RESET FOR RETEST to verify album ZIPs and copy the library to an empty Inbox. The live library stays in place.',wrap=True))
                entry = QLineEdit()
                layout.addWidget(entry)
                go = button('Back up && start retest',dlg.accept,'primary')
                go.setEnabled(False)
                entry.textChanged.connect(lambda value:go.setEnabled(value=='RESET FOR RETEST'))
                layout.addWidget(go)
                layout.addWidget(button('Cancel',dlg.reject))
                dlg.resize(710,425)
                self.ingest.backup.finish()
                if dlg.exec() and entry.text()=='RESET FOR RETEST':
                    self.ingest.reset()
                    self.job({'op':'retest_full_prepare'},lambda _:self.command('ingest', retest=True),self.retest_error)
                else:
                    self.ingest.reset()
                    self.ingest.album.setText('Ready to scan')
                    self.ingest.phase.setText('Retest canceled')
            self.run_text(ask)
        self.job({'op':'retest_full_preview'},previewed,self.retest_error)

    def retest_error(self, message):
        self.ingest.finish(message)
        self.error(message)

    def retest_results(self):
        def finished(result):
            self.job({'op':'history','name':Path(result['transcript']).name},
                     lambda text:dialog_text(self,'Library retest results',text))
        self.job({'op':'retest_results'},finished)

    def restore_retest(self):
        if self.stack.currentWidget() is self.review and self.review.edits:
            self.review.save_then(self.restore_retest)
            return
        if QMessageBox.question(self,'Restore previous library and pending work',
                'Restore the library, Inbox, staging, and reviews from before the latest retest? '
                'The retest outputs will be kept in its recovery session.') == QMessageBox.StandardButton.Yes:
            self.navigate('Auto-Ingest')
            self.job({'op':'retest_full_restore'},self.retest_done,self.retest_error)

    def retest_done(self,result):
        self.transcript = result['transcript']
        self.show_run()

    def missing_albums(self, notice):
        albums = notice['choices']
        prompt = QMessageBox(self)
        prompt.setWindowTitle('Missing albums')
        prompt.setText(f'{len(albums)} albums are missing from the Music Library.')
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setInformativeText('\n'.join(albums[:8]) +
                                  ('\nSee details for the full list.' if len(albums) > 8 else ''))
        prompt.setDetailedText('\n'.join(albums))
        buttons = {prompt.addButton(title, role): action for title, role, action in (
            ('Retain ZIPs', QMessageBox.ButtonRole.AcceptRole, 'retain'),
            ('Restore albums', QMessageBox.ButtonRole.ActionRole, 'restore'),
            ('Permanently remove ZIPs', QMessageBox.ButtonRole.DestructiveRole, 'remove'))}
        prompt.setDefaultButton(prompt.addButton(QMessageBox.StandardButton.Cancel))
        prompt.exec()
        choice = buttons.get(prompt.clickedButton())
        if choice:
            self.ingest.phase.setText('Checking album backups again…')
            self.job(dict(op='resolve_backups', token=notice['token'], decision=choice),
                     self.ingest.phase.setText, self.error)

    def settings(self):
        state = config.load()
        from gui.storage import SettingsDialog, Storage
        dlg = SettingsDialog(self)
        dlg.setWindowTitle('Workstation settings')
        pages = QStackedWidget()
        QVBoxLayout(dlg).addWidget(pages)
        settings = QWidget()
        pages.addWidget(settings)
        storage = Storage(self, pages)
        pages.addWidget(storage)
        container = QVBoxLayout(settings)
        form = QFormLayout()
        container.addLayout(form)
        paths = {}
        for key,title in (('inbox','Inbox'),('music_library','Music Library')):
            row,line = box(True)
            entry = QLineEdit(state[key])
            paths[key] = entry
            line.addWidget(entry,1)
            def browse(e=entry,t=title):
                folder = QFileDialog.getExistingDirectory(dlg,t,e.text())
                if folder:
                    e.setText(folder)
            line.addWidget(button('Browse…',browse))
            form.addRow(title,row)
        region = QLineEdit(state['release_region'])
        region.setMaxLength(2)
        region.setToolTip('Two-letter region. Worldwide is the fallback.')
        form.addRow('Preferred release region',region)
        edit = QComboBox()
        edit.addItems(['Explicit','Clean'])
        edit.setCurrentText(state['recording_edit'].capitalize())
        form.addRow('Preferred edit',edit)
        naming = QComboBox()
        naming.setAccessibleName('Track filenames')
        for key, (description, _) in config.FILENAME_FORMATS.items():
            naming.addItem(description, key)
        naming.setCurrentIndex(naming.findData(state['filename_format']))
        example = label('', 'muted', True)
        def show_filename():
            example.setText(config.track_stem(naming.currentData(), 'Caravan Palace', 'Panic', 9, 'Dramophone') + '.flac')
        naming.currentIndexChanged.connect(show_filename)
        show_filename()
        form.addRow('Track filenames', naming)
        form.addRow('Preview', example)
        retention = QComboBox()
        retention.addItems(['Ask', 'Retain', 'Remove'])
        retention.setCurrentText(state['backup_retention'])
        retention.setToolTip('How Backup Library handles albums removed since the previous full backup. '
                             'Remove permanently deletes eligible ZIPs.')
        form.addRow('Missing album backups', retention)
        timeout = QSpinBox()
        timeout.setRange(5,600)
        timeout.setValue(state['review_timeout_seconds'])
        timeout.setSuffix(' s')
        form.addRow('Review timeout',timeout)
        palette = dict(state['theme'])
        def palette_dialog():
            editor = QDialog(dlg)
            editor.setWindowTitle('Workstation colors')
            fields = QFormLayout(editor)
            for key,color in palette.items():
                pick = button(color,lambda:None)
                def choose(_=False,k=key,b=pick):
                    chosen = QColorDialog.getColor(QColor(palette[k]),editor,k.capitalize())
                    if chosen.isValid():
                        palette[k] = chosen.name()
                        b.setText(chosen.name())
                pick.clicked.connect(choose)
                fields.addRow(key.capitalize(),pick)
            fields.addRow(button('Done',editor.accept))
            editor.exec()
        form.addRow('Palette',button('Workstation colors…',palette_dialog))
        message = label('','message',True)
        container.addWidget(message)
        def save():
            try:
                values = {key:(entry.text() if entry.text()==state[key] else config.parse_dropped_path(entry.text()))
                          for key,entry in paths.items()}
                config.save(dict(state,**values,theme=palette,release_region=region.text().upper(),
                    recording_edit=edit.currentText().lower(), review_timeout_seconds=timeout.value(),
                    filename_format=naming.currentData(), backup_retention=retention.currentText()))
            except (ValueError,OSError) as exc:
                message.setText(str(exc))
                return
            self.theme()
            dlg.accept()
        actions,line = box(True)
        line.addWidget(button('Storage and recovery', storage.show_page))
        line.addStretch()
        line.addWidget(button('Cancel',dlg.reject))
        line.addWidget(button('Save settings',save,'primary'))
        container.addWidget(actions)
        dlg.resize(660,300)
        dlg.exec()

    def closeEvent(self,event):
        if self.sync.dialog and self.sync.dialog.task:
            event.ignore()
            self.sync.dialog.raise_()
            return
        if self.process or self.review.batch_busy:
            self.exit_after = QMessageBox.question(self,'Operation in progress',
                'Close MIXIE when the current operation finishes?')==QMessageBox.StandardButton.Yes
            event.ignore()
        elif self.review.edits:
            choice = QMessageBox.question(self,'Unsaved edits','Save these album edits before closing?',
                QMessageBox.StandardButton.Save|QMessageBox.StandardButton.Discard|QMessageBox.StandardButton.Cancel)
            if choice==QMessageBox.StandardButton.Save:
                event.ignore()
                self.review.save_then(self.close)
            elif choice==QMessageBox.StandardButton.Discard:
                event.accept()
            else:
                event.ignore()
        else:
            event.accept()


def launch():
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName('MIXIE')
    app.setOrganizationName('OMNIWOLF')
    window = Window()
    window.show()
    return app.exec()

