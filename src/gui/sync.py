"""Sync setup, interactive preview and transfer controls for the existing workstation."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
import time

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QInputDialog, QLineEdit, QListWidget, QMessageBox,
    QPlainTextEdit, QProgressBar, QStackedWidget, QTabWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

import mixie_config as config
import sync.planner as engine
from sync.planner import DANGER, WRITES
from sync.devices import (BACKUP_FIELDS, card_backup, LEVELS, MODES, MUSIC_AND_COVER, VERIFICATION,
                          Options, eject, identify, preferences, profile_options, remember,
                          removable, write_state)
from sync.files import roots
from sync.transfer import Cancelled, Control, apply
from gui.widgets import box, button, label, scroll

YES = QMessageBox.StandardButton.Yes
CHECKED = Qt.CheckState.Checked
UNCHECKED = Qt.CheckState.Unchecked


def ask(parent, title, prompt):
    msg = QMessageBox(QMessageBox.Icon.Question, title, '', YES | QMessageBox.StandardButton.No, parent)
    msg.setTextFormat(Qt.TextFormat.PlainText)
    msg.setText(prompt)
    msg.setDefaultButton(QMessageBox.StandardButton.No)
    return msg.exec() == YES


def choice(items):
    widget = QComboBox()
    widget.addItems([str(x) for x in items])
    return widget


def size(value):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024:
            break
        value /= 1024
    return f'{value:,.2f} {unit}'


def row(*widgets):
    host, layout = box(True)
    for control in widgets:
        if control is None:
            layout.addStretch()
        else:
            layout.addWidget(control)
    return host


class Task(QThread):
    update = Signal(str, object, object, str)

    def __init__(self, parent, job):
        super().__init__(parent)
        self.job = job
        self.error = ''
        self.last = 0

    def progress(self, phase, index, total, text):
        now = time.monotonic()
        if phase in ('Batch', 'Measuring loudness') or index == total or now - self.last > .055:
            self.update.emit(phase, index, total, text)
            self.last = now

    def run(self):
        try:
            self.result = self.job(self.progress)
        except Cancelled:
            self.error = 'Stopped.'
        except BlockingIOError:
            self.error = 'Another operation is using the library. Try again once it finishes.'
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class Setup(QWidget):
    def __init__(self, parent, data):
        super().__init__(parent)
        self.data = data
        self.loaded = None
        self.detected = None
        layout = QVBoxLayout(self)
        self.profile = choice(['Global defaults', *sorted(data['profiles'])])
        self.profile.activated.connect(self.load)
        layout.addWidget(row(label('Profile', 'section'), self.profile,
                             button('Save profile…', self.save_profile),
                             button('Save defaults', self.save_defaults)))
        self.path = QLineEdit()
        self.path.setPlaceholderText('Choose a mounted Music folder')
        layout.addWidget(row(label('Destination'), self.path, button('Browse…', lambda: self.browse(self.path))))
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.form = {}
        def form(title):
            body = QWidget()
            form = QFormLayout(body)
            form.setSpacing(10)
            self.tabs.addTab(scroll(body), title)
            return form

        def field(form, title, key, control):
            self.form[key] = control
            form.addRow(title, control)

        files = form('Folders && files')
        files.addRow(row(button('Music + Cover Only', self.music_and_cover),
                         label('One folder per album with all tracks and cover.jpg. '
                               'Uses Update and leaves trash alone.', 'muted', True)))
        field(files, 'Sync mode', 'mode', choice(MODES))
        self.levels = [choice(LEVELS) for _ in range(4)]
        files.addRow('Folder order', row(*self.levels))
        field(files, 'Album folder', 'album_format', choice(['Album', 'Artist - Album', 'Year - Album']))
        field(files, 'Disc folders', 'discs', choice(['Automatic', 'Separate', 'Combined']))
        field(files, 'Track filenames', 'filename', choice([x[0] for x in config.FILENAME_FORMATS.values()]))
        field(files, 'Artist in filename', 'filename_artist', choice(LEVELS[:2]))
        self.example = label('', 'sub', True)
        files.addRow('Example', self.example)
        files.addRow(label('Changes apply once unless you save this profile or the global defaults.', 'muted', True))
        for control in [*self.form.values(), *self.levels]:
            control.currentIndexChanged.connect(self.sample)

        art = form('Compatibility')
        field(art, 'Embedded artwork', 'artwork', choice(['Original', 'JPEG', 'PNG', 'Remove']))
        field(art, 'Maximum pixels', 'resolution', choice(['Original', 1200, 800, 600, 300]))
        field(art, 'Folder artwork', 'external_cover', QCheckBox('Include cover.jpg'))
        field(art, 'Single discs', 'omit_single_disc', QCheckBox('Omit disc tags on the device copy'))
        field(art, 'Guest credits', 'featured_titles', QCheckBox('Move featured artists to titles'))
        self.form['featured_titles'].setToolTip(
            'Use the lead artist for player tags and folders. A saved artist grouping can select '
            'the lead even when listed second. The library keeps the full credit.')
        leads = QLineEdit()
        leads.setPlaceholderText('Optional, separate names with semicolons')
        field(art, 'Lead artists', 'featured_leads', leads)
        self.form['featured_titles'].toggled.connect(leads.setEnabled)
        leads.setEnabled(False)
        art.addRow(label('For joint credits like Lead & Guest, enter Lead to get '
                         'Lead / Album / Song (feat. Guest). Saved library groups also apply.', 'muted', True))
        field(art, 'Track ReplayGain', 'replaygain', QCheckBox('Normalize playback volume on this device'))
        art.addRow(row(button('Use H2 settings', self.h2), None))
        art.addRow(label('Sets JPEG covers, guest titles, single-disc omission and track gain. On Rockbox, select Track Gain '
                         'with Prevent Clipping and 0 dB preamp. The library stays unchanged.', 'muted', True))
        storage = form('Storage && discovery')
        spin = QDoubleSpinBox()
        spin.setRange(.01, 999999)
        self.form.update(reserve=spin, unit=choice(['GiB', 'MiB', '%']))
        storage.addRow('Keep free', row(spin, self.form['unit'], None))
        field(storage, 'Verification', 'verification', choice(VERIFICATION))
        self.form['verification'].setToolTip(
            'Quick reuses unchanged tags on both sides. Standard rereads device tags. '
            'Deep also hashes the music on both sides. Every transfer is read back.')
        field(storage, 'Device-only tracks', 'discovery', choice(['Copy to Inbox', 'Ask', 'Ignore']))
        self.trash = QLineEdit()
        self.trash.setPlaceholderText('Optional · disabled by default')
        storage.addRow('Trash folder', row(self.trash, button('Find', self.find_trash),
                                           button('Browse…', lambda: self.browse(self.trash))))
        field(storage, 'Trash cleanup', 'empty_trash', QCheckBox('Include emptying the entire folder in preview'))
        storage.addRow(label('Permanent removal requires confirmation. Only the selected Music folder is scanned for tracks.',
                             'muted', True))
        from gui.cards import Cards
        self.cards = Cards(parent, self)
        self.tabs.addTab(scroll(self.cards), 'Device backup')
        work = form('Workstation')
        self.busy = choice(['Ask', 'Queue', 'Block'])
        self.busy.setCurrentText(data['busy'])
        self.detect = QCheckBox('Offer setup when a removable volume connects')
        self.detect.setChecked(data['detect'])
        work.addRow('If another task is running', self.busy)
        work.addRow('Detection', self.detect)
        work.addRow(row(button('Reset ignored devices', self.reset_ignored),
                        button('Save workstation preferences', self.save_workstation), None))
        work.addRow(label('Queue prepares a new preview only. Transfers always wait for your approval.', 'muted', True))
        self.load()

    def music_and_cover(self):
        self.set_fields(MUSIC_AND_COVER)

    def h2(self):
        self.form['artwork'].setCurrentText('JPEG')
        for key in ('replaygain', 'omit_single_disc', 'external_cover', 'featured_titles'):
            self.form[key].setChecked(True)

    def sample(self):
        from sync.music import Track, layout
        from sync.files import Entry
        sample = Track(Entry(Path('Dramophone.flac'), ()), 'Caravan Palace', 'Caravan Palace',
                       'Panic', 'Dramophone', 'Electro swing', '2012', '', 1, 1, 9, 14, 0, '', 0, False)
        try:
            self.example.setText(str(layout(sample, self.options())))
        except ValueError as exc:
            self.example.setText(str(exc))

    def browse(self, widget):
        initial = widget.text() or self.path.text()
        if not initial and self.detected:
            initial = str(self.detected.root)
        folder = QFileDialog.getExistingDirectory(self, 'Choose a mounted folder', initial,
                                                   QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks)
        if folder:
            widget.setText(folder)

    def find_trash(self):
        try:
            dev = identify(self.path.text())
            paths = [str(root / name) for root in dict.fromkeys([dev.root, dev.root.parent, dev.mount])
                     for name in ('.trash', '.Trash', '.Trashes', '.Trash-1000')
                     if (root / name).is_dir() and not (root / name).is_symlink()]
            if not paths:
                raise ValueError('No dedicated trash folder found.')
            selected, ok = QInputDialog.getItem(self, 'Trash folder', 'Approve a folder for this storage', paths, 0, False)
            if ok:
                roots(dev.root, replace(self.options(), trash=selected))
                self.trash.setText(selected)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, 'Trash', str(exc))

    def options(self):
        params = {}
        for key, widget in self.form.items():
            if isinstance(widget, QCheckBox):
                value = widget.isChecked()
            elif isinstance(widget, QLineEdit):
                value = widget.text().strip()
            elif isinstance(widget, QDoubleSpinBox):
                value = widget.value()
            elif key == 'resolution':
                value = int(widget.currentText()) if widget.currentIndex() else 0
            elif key == 'filename':
                value = list(config.FILENAME_FORMATS)[widget.currentIndex()]
            else:
                value = widget.currentText()
            params[key] = value
        params['folders'] = tuple(c.currentText() for c in self.levels if c.currentText() != 'None') or ('None',)
        params['trash'] = self.trash.text().strip()
        return Options(**params, **self.cards.values())

    def load(self, index=0, device=None):
        name = self.profile.itemText(index) if index else ''
        self.profile.setCurrentIndex(index)
        profile = self.data['profiles'].get(name)
        options = profile_options(self.data, name)
        self.loaded = None
        self.trash.clear()
        if profile:
            volume = device.volume if device and device.volume in profile['cards'] else profile['last']
            card = profile['cards'][volume]
            self.loaded = volume, card
            mount = device.mount if device else Path(card['mount'])
            if not device:
                for connected in removable():
                    if connected.volume == volume:
                        mount = connected.mount
                        break
            self.path.setText(str(mount / card['folder']))
            trash = card['trash']
            if trash and mount != Path(card['mount']):
                trash = str(mount / Path(trash).relative_to(card['mount']))
            options = replace(options, trash=trash, empty_trash=card['empty_trash'], **card_backup(card, mount))
            self.trash.setText(trash)
        self.cards.load(options)
        self.set_fields(asdict(options))

    def set_fields(self, values):
        folders = values['folders']
        for i, control in enumerate(self.levels):
            control.setCurrentText(folders[i] if i < len(folders) else 'None')
        for key, widget in self.form.items():
            if key not in values:
                continue
            value = values[key]
            if isinstance(widget, QCheckBox):
                widget.setChecked(value)
            elif isinstance(widget, QLineEdit):
                widget.setText(value)
            elif isinstance(widget, QDoubleSpinBox):
                widget.setValue(value)
            elif key == 'filename':
                widget.setCurrentIndex(list(config.FILENAME_FORMATS).index(value))
            else:
                widget.setCurrentText(str(value or 'Original'))
        self.sample()

    def settings(self):
        path = config.parse_dropped_path(self.path.text())
        dev = identify(path)
        if self.detected and (path == str(self.detected.root) or self.detected.root in Path(path).parents):
            self.detected.verify()
        if self.loaded:
            volume, card = self.loaded
            if (volume != dev.volume or card['folder'] != str(dev.root.relative_to(dev.mount))
                    or dev.player != card['player']):
                if not ask(self, 'Different storage', f'Use these preferences once on {path}? '
                           'Trash cleanup and device backups will be disabled. Save a profile to remember this storage.'):
                    return None
                self.trash.clear()
                self.cards.load()
                self.form['empty_trash'].setChecked(False)
        return dev, self.options()

    def save(self):
        write_state('profiles.json', self.data)

    def save_workstation(self):
        self.data.update(busy=self.busy.currentText(), detect=self.detect.isChecked())
        self.save()
        QMessageBox.information(self, 'Sync', 'Saved workstation preferences.')

    def reset_ignored(self):
        self.data['ignored'] = []
        self.save_workstation()

    def save_profile(self):
        name, ok = QInputDialog.getText(self, 'Save or duplicate profile', 'Profile name',
                                        text=self.profile.currentText() if self.profile.currentIndex() else '')
        name = name.strip()
        if not ok or not name or name == 'Global defaults':
            return
        try:
            opts = self.options()
            path = config.parse_dropped_path(self.path.text())
            dev = roots(path, opts)[2]
            if opts.device_backup != 'Disabled':
                from sync.snapshots import source
                source(dev, opts)
            if name in self.data['profiles'] and not ask(self, 'Save profile', f'Update {name} for {dev.root}?'):
                return
            remember(self.data, name, dev, opts)
            self.save()
            if self.profile.findText(name) < 0:
                self.profile.addItem(name)
            self.load(self.profile.findText(name), dev)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, 'Profile', str(exc))

    def save_defaults(self):
        try:
            self.data['defaults'] = asdict(replace(self.options(), empty_trash=False, trash='', **BACKUP_FIELDS))
            self.save()
            QMessageBox.information(self, 'Sync', 'Saved defaults. Trash approval stays with the device.')
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, 'Defaults', str(exc))


class ReviewPlan(QWidget):
    def __init__(self):
        super().__init__()
        self.layout_box = QVBoxLayout(self)
        self.summary = label('', 'sub', True)
        self.capacity = QProgressBar()
        self.capacity.setTextVisible(False)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Operation / album / file', 'Plan', 'Size'])
        self.tree.setColumnWidth(0, 420)
        self.tree.setColumnWidth(1, 405)
        self.tree.setAlternatingRowColors(False)
        self.proceed = button('Begin sync', lambda: None, 'primary')
        self.refresh = QTimer(self)
        self.refresh.setSingleShot(True)
        self.refresh.timeout.connect(self.updated)
        self.tree.itemChanged.connect(lambda *_: self.refresh.start(0))
        self.layout_box.addWidget(self.summary)
        self.layout_box.addWidget(self.capacity)
        self.layout_box.addWidget(self.tree)
        self.layout_box.addWidget(row(button('Select all', lambda: self.toggle(CHECKED)),
                                       button('Clear', lambda: self.toggle(UNCHECKED)),
                                       button('Always exclude', self.exclude),
                                       button('Edit exclusions', self.manage), None, self.proceed))

    def display(self, plan):
        self.plan = plan
        self.blocked = plan.excluded | plan.missing
        self.items = {}
        self.rows = {}
        self.tree.blockSignals(True)
        self.tree.clear()
        sections = {}
        palette = config.load()['theme']
        editions = {}
        for a in plan.actions:
            editions.setdefault((a.display_artist, a.display_album), set()).add(a.group)

        def section(path):
            if path not in sections:
                parent = section(path[:-1]) if len(path) > 1 else self.tree
                item = QTreeWidgetItem(parent, [path[-1]])
                if path[0] in WRITES:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsAutoTristate | Qt.ItemFlag.ItemIsUserCheckable)
                if len(path) == 1:
                    tone = 'warning' if path[0] in DANGER or path[0] == 'Conflict' else 'accent'
                    if path[0] == 'Unchanged':
                        tone = 'success'
                    item.setForeground(0, QColor(palette[tone]))
                sections[path] = item
            return sections[path]
        counts = Counter(a.kind for a in plan.actions)
        for i, a in enumerate(plan.actions):
            group = (a.kind,)
            if a.display_artist:
                album = a.display_album or 'Unknown album'
                if len(editions[a.display_artist, a.display_album]) > 1:
                    album += ' · ' + (a.group.rsplit(' / ', 1)[-1] or 'Unspecified edition')
                group += (a.display_artist, album)
            node = section(group)
            item = QTreeWidgetItem(node, [a.target, a.reason, size(a.amount) if a.amount else ''])
            self.rows[i] = item
            for col in (0, 1):
                item.setToolTip(col, item.text(col))
            if a.kind in WRITES:
                item.setCheckState(0, CHECKED if a.selected else UNCHECKED)
                self.items[i] = item
            if a.kind == 'Trash':
                for f in plan.trash_files:
                    child = QTreeWidgetItem(item, [f, 'Permanent deletion', size(plan.trash_files[f].size)])
                    child.setFlags(child.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        for kind, count in counts.items():
            sections[(kind,)].setText(0, f'{kind}   ·   {count}')
        self.tree.blockSignals(False)
        self.updated()

    def selection(self):
        return {i for i, item in self.items.items() if item.checkState(0) == CHECKED}

    def toggle(self, state):
        self.tree.blockSignals(True)
        for item in self.items.values():
            item.setCheckState(0, state)
        self.tree.blockSignals(False)
        self.updated()

    def updated(self, *_):
        selected = self.selection()
        peak, deficit, incoming = self.plan.space(selected)
        free = self.plan.free
        summary = (f'{len(selected)} selected   ·   {size(free)} free   ·   {size(self.plan.minimum)} reserved'
                   f'   ·   {size(peak)} needed   ·   {size(incoming)} to Inbox')
        if deficit:
            summary += f'\nDeselect at least {size(deficit)} to continue.'
        self.summary.setText(summary)
        self.capacity.setValue(min(100, int(100 * (peak + self.plan.minimum) / max(1, free))))
        self.proceed.setEnabled(not deficit)
        self.proceed.setText('Begin sync' if selected else 'Save inventory')

    def exclude(self):
        current = self.tree.currentItem()
        targets = []
        for i, item in self.rows.items():
            pointer = item
            while pointer and pointer is not current:
                pointer = pointer.parent()
            a = self.plan.actions[i]
            if pointer and a.key in self.plan.tracks and not a.cover and a.kind not in INCOMING:
                targets.append(a)
        if not targets:
            QMessageBox.information(self, 'Exclusions', 'Select a library track or album to exclude.')
            return
        scope, ok = QInputDialog.getItem(self, 'Always exclude', 'Apply to', ['Album', 'Artist', 'Track'], 0, False)
        if not ok:
            return
        def identity(action):
            return {'Artist': 'artist:'+action.artist, 'Album': 'album:'+action.group,
                    'Track': 'track:'+action.key}[scope]
        self.blocked.update(map(identity, targets))
        for i, item in self.items.items():
            if identity(self.plan.actions[i]) in self.blocked:
                item.setCheckState(0, UNCHECKED)

    def manage(self):
        dlg = QDialog(self)
        dlg.setWindowTitle('Check exclusions to remove')
        view = QListWidget()
        view.addItems(sorted(self.blocked))
        for i in range(view.count()):
            view.item(i).setCheckState(UNCHECKED)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout = QVBoxLayout(dlg)
        layout.addWidget(view)
        layout.addWidget(buttons)
        dlg.resize(570, 350)
        if dlg.exec():
            removed = set()
            for i in range(view.count()):
                if view.item(i).checkState() == CHECKED:
                    removed.add(view.item(i).text())
            self.blocked.difference_update(removed)
            for j, item in self.items.items():
                a = self.plan.actions[j]
                keys = {'album:'+a.group, 'artist:'+a.artist, 'track:'+a.key}
                if a.kind == 'Copy' and keys & removed and not keys & self.blocked:
                    item.setCheckState(0, CHECKED)


class SyncDialog(QWidget):
    """Sync lives in the workstation stack, including during transfers."""
    finished = Signal()

    def __init__(self, window, data):
        super().__init__(window)
        self.window = window
        self.setWindowTitle('MIXIE · Sync')
        self.task = self.control = self.plan = self.report = None
        self.resize(min(1030, window.width()), min(710, window.height()))
        layout = QVBoxLayout(self)
        self.heading = label('Sync', 'title')
        self.status = label('', 'muted', True)
        self.setup = Setup(self, data)
        self.review = ReviewPlan()
        self.review.proceed.clicked.connect(self.execute)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.setup)
        self.stack.addWidget(self.review)
        running, panel = box(False, 'panel', 18)
        panel.addStretch()
        self.filename = label('', 'sub', True)
        self.phase = label('', 'section', True)
        self.bar = QProgressBar()
        self.overall = QProgressBar()
        self.bar.setTextVisible(False)
        self.overall.setTextVisible(False)
        self.overall.setObjectName('overallProgress')
        self.counter = label('', 'muted')
        self.timing = label('', 'muted')
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.tick)
        self.pause = button('Pause', self.toggle)
        self.stop = button('Cancel', self.cancel)
        self.working = running
        for widget in (self.filename, self.phase, self.bar, self.counter, self.overall, self.timing):
            panel.addWidget(widget)
        panel.addWidget(row(None, self.pause, self.stop))
        panel.addStretch()
        self.stack.addWidget(running)
        summary, results = box()
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.accept_inbox = button('Ingest discoveries', self.handoff, 'primary')
        self.unmount = button('Eject', self.eject)
        results.addWidget(self.details)
        results.addWidget(row(button('Copy report', lambda: QApplication.clipboard().setText(self.details.toPlainText())),
                              button('Retry with fresh preview', self.preview), None, self.accept_inbox, self.unmount))
        self.stack.addWidget(summary)
        self.back = button('Back to setup', self.configure)
        self.close_btn = button('Close', self.reject)
        self.preview_btn = button('Preview sync', self.preview, 'primary')
        layout.addWidget(self.heading)
        layout.addWidget(self.status)
        layout.addWidget(self.stack, 1)
        layout.addWidget(row(self.back, None, self.close_btn, self.preview_btn))
        self.configure()

    def configure(self):
        self.setup.setEnabled(True)
        self.stack.setCurrentIndex(0)
        self.preview_btn.show()
        self.back.hide()
        self.heading.setText('Sync')
        self.status.setText('Choose a music folder to compare with your library.')

    def start(self, work, success, title):
        self.control = Control()
        self.pause.setText('Pause')
        self.pause.setEnabled(True)
        self.stop.setEnabled(True)
        self.preview_btn.hide()
        self.close_btn.hide()
        self.back.hide()
        self.stack.setCurrentIndex(2)
        self.heading.setText(title)
        self.status.clear()
        self.phase.setText('Preparing…')
        self.filename.clear()
        self.counter.clear()
        self.started = time.monotonic()
        self.last_event = self.started
        self.tick()
        self.clock.start(1000)
        self.bar.setRange(0, 0)
        self.overall.setVisible(title == 'Transferring')
        self.overall.setRange(0, 0)
        self.task = Task(self, work)
        self.task.update.connect(self.progress)
        def finished():
            self.clock.stop()
            task = self.task
            self.task = None
            self.close_btn.show()
            self.back.show()
            if task.error:
                self.configure()
                self.status.setText(task.error)
            else:
                success(task.result)
            task.deleteLater()
        self.task.finished.connect(finished)
        self.task.start()

    def tick(self):
        now = time.monotonic()
        elapsed = int(now - self.started)
        idle = int(now - self.last_event)
        text = f'Elapsed   {elapsed // 60:02}:{elapsed % 60:02}'
        if not self.control.running.is_set():
            text += '    ·    Pause requested'
        elif idle >= 4:
            text += f'    ·    Last progress update {idle}s ago'
        self.timing.setText(text)

    def progress(self, phase, index, total, path):
        self.last_event = time.monotonic()
        if phase == 'Batch':
            self.overall.setRange(0, total)
            self.overall.setValue(index)
            self.counter.setText(f'{index} of {total} operations completed')
        else:
            self.bar.setRange(0, 1000 if total else 0)
            self.bar.setValue(round(1000 * index / max(total, 1)))
            units = f'{size(index)} / {size(total)}' if phase in ('Copying', 'Verifying') else f'{index:,} / {total:,}'
            self.phase.setText(phase + (f'   {round(index*100/total)}%    ·    {units}' if total else ''))
        self.filename.setText(path)

    def toggle(self):
        if self.control.running.is_set():
            self.control.running.clear()
            self.pause.setText('Resume')
            self.status.setText('Pausing at the next safe point.')
        else:
            self.control.running.set()
            self.pause.setText('Pause')
            self.status.clear()

    def cancel(self):
        after = False
        if self.heading.text() == 'Transferring':
            msg = QMessageBox(self)
            msg.setWindowTitle('Cancel sync')
            msg.setText('Keep all verified copies. When should Sync stop?')
            now = msg.addButton('Stop now', QMessageBox.ButtonRole.DestructiveRole)
            album = msg.addButton('Finish album and stop', QMessageBox.ButtonRole.AcceptRole)
            msg.addButton('Keep going', QMessageBox.ButtonRole.RejectRole)
            msg.exec()
            if msg.clickedButton() not in (album, now) or not self.task:
                return
            after = msg.clickedButton() == album
        self.control.stop(after)
        self.status.setText('Stopping after this album…' if after else 'Stopping safely…')
        self.pause.setEnabled(False)
        self.stop.setEnabled(False)

    def preview(self):
        try:
            selection = self.setup.settings()
            if not selection:
                return
            device, opts = selection
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        def work(progress):
            import mixie
            def feedback(*args):
                self.control.check()
                progress(*args)
            with mixie.ingest_session():
                device.verify()
                return engine.preview(device.root, opts, feedback)
        if self.window.sync.busy():
            self.window.sync.queued = lambda: self.start(work, self.planned, 'Comparing music')
            self.status.setText('Queued. The device will be checked again before comparison.')
            self.setup.setDisabled(True)
            self.preview_btn.hide()
            return
        self.start(work, self.planned, 'Comparing music')

    def planned(self, plan):
        self.preview_btn.setText('Preview sync')
        self.plan = plan
        self.heading.setText('Sync preview')
        self.status.setText(f'{plan.options.mode}   ·   {plan.device.root}   ' + ' '.join(plan.warnings[:3]))
        self.review.display(plan)
        self.stack.setCurrentIndex(1)
        self.review.tree.expandToDepth(0)

    def execute(self):
        selected = self.review.selection()
        choices = [self.plan.actions[i] for i in selected]
        danger = Counter(a.kind for a in choices if a.kind in DANGER)
        backup = ''
        if self.plan.options.device_backup == 'Automatic':
            backup = f'First back up non-music files from {self.plan.options.backup_root}.\n'
        if danger:
            text = ', '.join(f'{k} × {n}' for k, n in danger.items())
            if 'Trash' in danger:
                text += f'\nPermanently empty all contents of {self.plan.trash.root}.'
            if not ask(self, 'Confirm permanent changes', backup + f'{self.plan.device.root}\n{text}\nContinue?'):
                return
        elif not ask(self, 'Confirm sync', backup + f'Apply {len(choices)} operations and save the inventory for {self.plan.device.root}?'):
            return
        exclusions = set(self.review.blocked)
        self.start(lambda progress: apply(self.plan, selected, confirmed=True, exclusions=exclusions,
                                          control=self.control, progress=progress), self.completed, 'Transferring')

    def completed(self, report):
        self.heading.setText('Sync report · ' + report.text().splitlines()[0])
        self.report = report
        if report.backup:
            self.setup.cards.refresh()
        self.stack.setCurrentIndex(3)
        self.status.setText(str(self.plan.device.root))
        extra = [f'{a.kind}   {a.target}   {a.reason}' for a in self.plan.actions if a.kind not in WRITES]
        self.details.setPlainText(report.text() + '\n' + '\n'.join(extra))
        self.unmount.setEnabled(True)
        complete = bool(report.discovered and not report.errors and not report.cancelled)
        self.accept_inbox.setVisible(complete)
        if complete:
            count = sum(map(len, report.discovered.values()))
            if ask(self, 'Device discovery', f'{count} tracks copied to Inbox and verified.\nIngest and scan these downloads now?'):
                self.handoff()

    def handoff(self):
        self.finished.emit()
        self.window.command('ingest', discoveries=self.report.discovered)

    def eject(self):
        try:
            eject(self.plan.device)
            self.unmount.setDisabled(True)
            self.status.setText('Storage unmounted.')
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

    def reject(self):
        if self.task:
            self.cancel()
        else:
            self.finished.emit()

    def closeEvent(self, event):
        if self.task:
            event.ignore()
            self.cancel()
        else:
            super().closeEvent(event)


class SyncController(QObject):
    """Device arrival offers a choice. Even a queued operation only previews."""
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.dialog = None
        self.queued = None
        self.announcing = False
        self.seen = set()
        self.watch = QTimer(self)
        self.watch.timeout.connect(self.poll)
        self.watch.start(3000)

    def busy(self):
        return bool(self.window.process or self.window.review.batch_busy)

    def request(self, device=None, profile='', *, once=False):
        if self.dialog:
            self.window.stack.setCurrentWidget(self.dialog)
            return
        try:
            data = preferences()
            if self.busy():
                mode = data['busy']
                if mode == 'Ask':
                    prompt = QMessageBox(self.window)
                    prompt.setText('Another operation is running. Queue a fresh sync preview?')
                    queue = prompt.addButton('Queue preview', QMessageBox.ButtonRole.AcceptRole)
                    prompt.addButton('Cancel', QMessageBox.ButtonRole.RejectRole)
                    remember_choice = QCheckBox('Remember my choice')
                    prompt.setCheckBox(remember_choice)
                    prompt.exec()
                    mode = 'Queue' if prompt.clickedButton() == queue else 'Block'
                    if remember_choice.isChecked():
                        data['busy'] = mode
                        write_state('profiles.json', data)
                if mode == 'Block':
                    self.window.error('Finish the current task before starting Sync.')
                    return
            if self.window.review.edits and not self.busy():
                self.window.review.save_then(lambda: self.request(device, profile, once=once))
                return
            dlg = SyncDialog(self.window, data)
            if device:
                device.verify()
                dlg.setup.detected = device
                if profile:
                    dlg.setup.load(dlg.setup.profile.findText(profile), device)
                else:
                    music = device.root / 'Music'
                    if music.is_dir() and not music.is_symlink():
                        dlg.setup.path.setText(str(music))
                    if not once:
                        dlg.status.setText('Choose your Music folder and save a profile to recognize this device.')
            self.dialog = dlg
            previous = self.window.stack.currentWidget()
            self.window.stack.addWidget(dlg)
            self.window.stack.setCurrentWidget(dlg)
            self.window.busy(True)
            def closed(*_):
                self.dialog = None
                self.window.stack.removeWidget(dlg)
                self.window.stack.setCurrentWidget(previous)
                self.window.busy(self.busy())
                self.queued = None
                dlg.deleteLater()
            dlg.finished.connect(closed)
            if self.busy():
                dlg.preview_btn.setText('Queue preview')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.window.error(f'Sync could not start. {exc}')

    def poll(self):
        if self.queued and not self.busy() and self.dialog:
            run = self.queued
            self.queued = None
            run()
            return
        if self.announcing or self.dialog or QApplication.activeModalWidget() or not self.window.isVisible():
            return
        try:
            data = preferences()
            if not data['detect']:
                return
            devices = removable()
            current = {(dev.volume, dev.session) for dev in devices}
            self.seen.intersection_update(current)
            for dev in devices:
                token = (dev.volume, dev.session)
                if token in self.seen or dev.volume in data['ignored']:
                    continue
                self.seen.add(token)
                self.announcing = True
                self.offer(dev, data)
                break
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.window.error(f'Device detection unavailable. {exc}')
        finally:
            self.announcing = False

    def offer(self, dev, data):
        profiles = [name for name, p in data['profiles'].items() if dev.volume in p['cards']]
        profile = profiles[0] if len(profiles) == 1 else ''
        prompt = QMessageBox(self.window)
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        if profile:
            title = profile
            if data['profiles'][profile]['cards'][dev.volume]['player'] != dev.player:
                title += ' · card in a different player or reader'
        else:
            matches = [name for name, p in data['profiles'].items() if dev.player and
                       any(card['player'] == dev.player for card in p['cards'].values())]
            title = ('New storage for ' + matches[0]) if matches else 'Add new device?'
        prompt.setText(f'{title}\n{dev.root}')
        setup = prompt.addButton('Open profile' if profile else 'Add device', QMessageBox.ButtonRole.AcceptRole)
        once = prompt.addButton('Sync once', QMessageBox.ButtonRole.ActionRole)
        ignore = prompt.addButton('Always ignore', QMessageBox.ButtonRole.ActionRole)
        later = prompt.addButton('Dismiss', QMessageBox.ButtonRole.RejectRole)
        prompt.setDefaultButton(later)
        prompt.exec()
        if prompt.clickedButton() == ignore:
            data['ignored'].append(dev.volume)
            write_state('profiles.json', data)
        elif prompt.clickedButton() == setup:
            self.request(dev, profile)
        elif prompt.clickedButton() == once:
            self.request(dev, once=True)
