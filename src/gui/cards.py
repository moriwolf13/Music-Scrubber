"""Device recovery stays on the Sync page, including file selection."""
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QLineEdit,
                               QListWidget, QListWidgetItem, QPlainTextEdit, QSpinBox, QWidget)

from gui.widgets import button, label
from sync import snapshots
from sync.devices import BACKUP_FIELDS


class Cards(QWidget):
    def __init__(self, page, setup):
        from gui.sync import choice, row
        super().__init__()
        self.page, self.setup = page, setup
        form = QFormLayout(self)
        self.mode = choice(['Disabled', 'Manual', 'Automatic'])
        self.root = QLineEdit()
        self.root.setPlaceholderText('Select the card root, including .rockbox')
        self.keep = QSpinBox()
        self.keep.setRange(2, 20)
        form.addRow('Device backup', row(self.mode, button('Back up now', self.backup), None))
        form.addRow('Card folder to back up', row(self.root, button('Browse…', lambda: setup.browse(self.root))))
        form.addRow('Backups to keep', self.keep)
        form.addRow(label('Automatic runs before Sync writes. Choose paths relative to the card, one per line. '
                          'Music and trash are skipped. Save the profile to remember this card.', 'muted', True))
        self.include, self.exclude = QPlainTextEdit(), QPlainTextEdit()
        for widget, title, hint in [(self.include, 'Only include', 'Empty includes all eligible files'),
                                    (self.exclude, 'Exclude', 'Example: Photos')]:
            widget.setPlaceholderText(hint)
            widget.setFixedHeight(56)
            form.addRow(title, widget)
        form.addRow(label('Restore settings and files', 'section'))
        self.target = QLineEdit()
        self.target.setPlaceholderText('Select the replacement or existing card')
        self.backups = QComboBox()
        form.addRow('Saved ZIP', row(self.backups, button('Refresh', self.refresh)))
        form.addRow('Restore folder', row(self.target, button('Browse…', lambda: setup.browse(self.target))))
        form.addRow(button('Verify and preview restore', self.preview))
        self.files = QListWidget()
        self.files.setMinimumHeight(170)
        self.replace = QCheckBox('Allow replacing selected existing files')
        self.panel = row(button('Select all', lambda: self.select(True)),
                         button('Clear', lambda: self.select(False)),
                         button('Restore selected…', self.restore, 'primary'))
        for w in self.files, self.replace, self.panel:
            form.addRow(w)
        self.clear()
        self.target.textChanged.connect(self.clear)
        self.backups.currentIndexChanged.connect(self.clear)
        self.refresh()

    def values(self):
        return dict(device_backup=self.mode.currentText(), backup_root=self.root.text().strip(),
                    backup_include=self.include.toPlainText(), backup_exclude=self.exclude.toPlainText(),
                    backup_keep=self.keep.value())

    def load(self, opts=None):
        data = BACKUP_FIELDS if opts is None else vars(opts)
        self.mode.setCurrentText(data['device_backup'])
        self.root.setText(data['backup_root'])
        self.include.setPlainText(data['backup_include'])
        self.exclude.setPlainText(data['backup_exclude'])
        self.keep.setValue(data['backup_keep'])
        self.target.clear()
        self.clear()

    def refresh(self):
        self.backups.clear()
        names = {card.get('device_key'): name for name, profile in self.setup.data['profiles'].items()
                 for card in profile['cards'].values()}
        try:
            store = snapshots.store()
            zips = [z for d in store.glob('?' * 64) for z in snapshots.history(d.name)]
            for z in sorted(zips, key=lambda p: p.name, reverse=True):
                when = datetime.fromtimestamp(int(z.name[:19]) / 1e9)
                key = z.parent.name
                self.backups.addItem(f'{when:%Y-%m-%d %H:%M}   {names.get(key, "Card")} · {key[:8]}', z)
        except (OSError, ValueError) as e:
            self.backups.addItem(str(e))

    def clear(self, *_):
        self.plan = None
        self.files.clear()
        self.replace.setChecked(False)
        for w in self.files, self.replace, self.panel:
            w.hide()

    def run(self, fn, done, title):
        import mixie
        def work(progress):
            with mixie.ingest_session():
                return fn(self.page.control.check, progress)
        self.page.start(work, done, title)

    def ready(self, text):
        self.page.configure()
        self.page.status.setText(text)
        self.refresh()

    def backup(self):
        from gui.sync import ask
        try:
            selection = self.setup.settings()
            if not selection:
                return
            music, opts = selection
            device = snapshots.source(music, opts)
            if ask(self, 'Device backup', f'Back up eligible files under {device.root}? '
                   f'Keep {opts.backup_keep} verified versions on this computer.'):
                self.run(lambda check, progress: snapshots.backup(music, opts, check, progress),
                         self.ready, 'Backing up device')
        except (OSError, ValueError) as error:
            self.page.status.setText(str(error))

    def preview(self):
        self.clear()
        try:
            path = self.backups.currentData()
            if not path:
                raise ValueError('Choose a device backup first.')
            device = snapshots.destination(self.target.text().strip())
            self.run(lambda check, progress: snapshots.preview_restore(path, device, check, progress),
                     self.display, 'Verifying device backup')
        except (OSError, ValueError) as error:
            self.page.status.setText(str(error))

    def display(self, plan):
        self.page.configure()
        self.plan = plan
        for name in sorted(plan.sizes):
            old = plan.existing[name]
            item = QListWidgetItem(('Existing  ' if old else 'New  ') + name, self.files)
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setCheckState(Qt.CheckState.Unchecked if old else Qt.CheckState.Checked)
        for w in self.files, self.replace, self.panel:
            w.show()
        self.page.status.setText(f'{len(plan.sizes)} verified files. New files selected. Review below.')

    def select(self, all_files):
        for i in range(self.files.count()):
            self.files.item(i).setCheckState(Qt.CheckState.Checked if all_files else Qt.CheckState.Unchecked)

    def restore(self):
        from gui.sync import ask
        plan = self.plan
        names = [self.files.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.files.count())
                 if self.files.item(i).checkState() == Qt.CheckState.Checked]
        count = sum(bool(plan.existing[k]) for k in names)
        if not names or (count and not self.replace.isChecked()):
            self.page.status.setText('Choose files and allow replacements if any selected files exist.')
            return
        if ask(self, 'Confirm device restore', f'Restore {len(names)} files to {plan.device.root}? '
               f'{count} existing files will be permanently replaced. Music sync is separate.'):
            self.clear()
            self.run(lambda check, progress: snapshots.restore(plan, names, confirmed=True,
                     replace=bool(count), check=check, progress=progress), self.ready, 'Restoring device files')
