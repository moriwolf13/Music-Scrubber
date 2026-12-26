"""Read-only storage overview and two independent, confirmed migration actions."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QGridLayout, QLineEdit, QPlainTextEdit,
                                QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from gui.sync import ask, row, size
from gui.widgets import button, label


class SettingsDialog(QDialog):
    """Keep the operation's owner alive until the worker returns."""
    def reject(self):
        if not self.parent().process:
            super().reject()

    def closeEvent(self, event):
        if self.parent().process:
            event.ignore()
        else:
            super().closeEvent(event)


class Storage(QWidget):
    def __init__(self, window, stack):
        super().__init__()
        self.owner, self.stack = window, stack
        self.data = {}
        layout = QVBoxLayout(self)
        self.back = button('Back to settings', lambda: stack.setCurrentIndex(0))
        layout.addWidget(row(label('M.I.X.I.E.  //  STORAGE', 'section'), None, self.back))
        self.path = label('', 'muted', True)
        layout.addWidget(self.path)
        self.grid = QGridLayout()
        layout.addLayout(self.grid)
        self.status = label('Inspect the backup history to check for missing recordings.', 'sub', True)
        layout.addWidget(self.status)
        self.message = QPlainTextEdit()
        self.message.setReadOnly(True)
        self.message.setMaximumHeight(125)
        layout.addWidget(self.message)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filter unmatched recordings by artist, album or song')
        self.search.textChanged.connect(self.filter)
        layout.addWidget(self.search)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Recover to Inbox', 'Size', 'Checksum'])
        self.tree.setRootIsDecorated(False)
        self.tree.setColumnWidth(0, 470)
        self.tree.setColumnWidth(1, 100)
        self.tree.itemChanged.connect(self.buttons)
        layout.addWidget(self.tree, 1)
        self.preview = button('Preview migration', lambda: self.run('preview'), 'primary')
        self.recover = button('Recover selected', self.copy)
        self.finish = button('Retire verified history…', self.discard)
        self.inspect = button('Preview staging', lambda: self.run('staging_preview'))
        self.clean = button('Clean staging…', self.clean_staging)
        self.with_extras = button('Preview staging with extras', lambda: self.run('staging_extras'))
        self.with_extras.setToolTip('Keep unmatched artwork, notes and cue sheets in .backups/Recovery/Extras.')
        layout.addWidget(row(self.preview, self.inspect, self.with_extras, None))
        layout.addWidget(row(self.recover, None, self.finish, self.clean))
        self.clock = QTimer(self)
        self.clock.setInterval(1000)
        self.clock.timeout.connect(self.tick)
        self.buttons()

    def show_page(self):
        self.stack.setCurrentWidget(self)
        self.window_dialog().resize(840, 660)
        self.run('space')

    def window_dialog(self):
        return self.stack.window()

    def filter(self, text):
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            item.setHidden(text.casefold() not in item.text(0).casefold())

    def selected(self):
        return [i+1 for i in range(self.tree.topLevelItemCount())
                if self.tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]

    def clean_staging(self):
        if not self.data.get('can_compact'):
            return
        total, count = self.data['eligible'], self.data['receipts']
        message = []
        if total:
            message.append(f'Remove {size(total)} of listed staging copies? Original tags on these copies '
                           'will be lost. Shared disk blocks can reduce actual space freed.')
        if self.data.get('extra_count'):
            message.append(f"Preserve {self.data['extra_count']} extra files in .backups/Recovery/Extras "
                           f"({size(self.data['extra_bytes'])} to copy) before cleanup.")
        if count:
            message.append(f'Merge {count} staging records into the local database? '
                           'Older releases cannot read these records.')
        if not total:
            message.append('No music copies will be removed.')
        message.append('Inbox, library, existing backups and pending reviews will stay in place.')
        if ask(self, self.clean.text().rstrip('…'), '\n\n'.join(message)):
            self.run('staging_apply')

    def buttons(self, *_):
        records_only = self.data.get('receipts') and not self.data.get('eligible')
        self.clean.setText('Consolidate records…' if records_only else 'Clean staging…')
        self.clean.setEnabled(bool(self.data.get('can_compact')))
        count = len(self.selected())
        self.recover.setText(f'Recover selected ({count})')
        self.recover.setEnabled(bool(count))
        self.finish.setEnabled(bool(self.data.get('can_finish')) and not count)

    def copy(self):
        numbers = self.selected()
        if ask(self, 'Recover recordings', f'Copy {len(numbers)} selected recordings into Inbox? '
               'This includes checked items hidden by the filter. All backups will remain in place.'):
            self.run('recover', numbers)

    def discard(self):
        if ask(self, 'Permanently retire verified history',
               f'Remove {size(self.data["eligible"])} of verified backup history? '
               'This permanently discards earlier tags, covers and original downloads in that set. '
               'The listed retests can no longer be restored. Unmatched recordings are kept.'):
            self.run('finish')

    def tick(self):
        self.elapsed += 1
        self.status.setText(f'{self.phase}  ·  {self.elapsed//60:02}:{self.elapsed%60:02}')

    def run(self, action, numbers=()):
        if self.owner.process:
            return
        keep = action == 'staging_extras' or (action == 'staging_apply' and self.data.get('keep_extras', False))
        if action == 'staging_extras':
            action = 'staging_preview'
        request = dict(op='storage', action=action, keep_extras=keep, token=self.data.get('token', ''), numbers=numbers)
        self.data = {}
        self.setEnabled(False)
        self.tree.clear()
        self.search.clear()
        self.phase = 'Checking storage'
        self.elapsed = -1
        self.tick()
        self.clock.start()
        self.owner.job(request, self.ready, self.failed, progress=self.update_phase)

    def update_phase(self, text):
        self.phase = text
        self.status.setText(text)

    def failed(self, text):
        self.clock.stop()
        self.setEnabled(True)
        self.message.setPlainText(text)
        self.status.setText('Stopped. Check the message and preview again.')
        self.buttons()

    def ready(self, data):
        self.clock.stop()
        self.data = data
        staging = data.get('staging', False)
        show_tracks = bool(data.get('tracks'))
        self.search.setVisible(show_tracks)
        self.tree.setVisible(show_tracks)
        self.message.setMaximumHeight(125 if show_tracks else 16777215)
        self.path.setText(f'{data["library"]}    ·    Last full check   {data["verified"]}')
        while self.grid.count():
            self.grid.takeAt(0).widget().deleteLater()
        for i, (title, value) in enumerate(data['sizes'].items()):
            self.grid.addWidget(label(title, 'muted'), i//2, i%2*2)
            self.grid.addWidget(label(size(value), 'sub'), i//2, i%2*2+1)
        self.message.setPlainText(data.get('message',
            'Preview staging checks working copies. The extras option preserves unmatched artwork, '
            'notes and booklets under Recovery if you approve cleanup.\n\n'
            'Library snapshots, source snapshots and archive rollback are older backups in .mixie_state. '
            'Retest sessions can hold previous music and work in progress. Preview migration checks '
            'which older copies have verified replacements.\n\n'
            'Sizes show stored files. Only a preview can estimate what you can reclaim.'))
        self.tree.blockSignals(True)
        for name, count, sha in data.get('tracks', ()):
            item = QTreeWidgetItem(self.tree, [name, size(count), sha])
            item.setToolTip(0, name)
            item.setCheckState(0, Qt.CheckState.Unchecked)
        self.tree.blockSignals(False)
        self.setEnabled(True)
        self.buttons()
        if staging and data.get('blocked'):
            self.status.setText('Preview only · Unfinished work needs review · Cleanup disabled')
        elif staging and data['receipts'] and not data['eligible']:
            self.status.setText(f"Preview complete · {data['receipts']} records only · No music to remove")
        elif 'token' in data:
            self.status.setText('Preview complete · ' + size(data['eligible']) + ' eligible for cleanup')
        else:
            self.status.setText('Storage overview')
