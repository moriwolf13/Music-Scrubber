"""Native, measured activity display for archive reads, writes and verification."""
from time import monotonic

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QProgressBar, QVBoxLayout, QWidget
from mixie_qt_widgets import label


def tint(widget,tone):
    if widget.property('tone') != tone:
        widget.setProperty('tone',tone)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def size(value):
    for unit in ('B','KiB','MiB','GiB','TiB'):
        if value < 1024 or unit=='TiB':
            return f'{value:.0f} {unit}' if unit=='B' else f'{value:.1f} {unit}'
        value /= 1024


def clock(seconds):
    seconds = int(seconds)
    return f'{seconds//60:02d}:{seconds%60:02d}'


class BackupProgress(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(3)
        self.title = label('','sub',True)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.detail = label('','muted',True)
        for widget in (self.title,self.bar,self.detail):
            layout.addWidget(widget)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.reset()

    def reset(self):
        self.timer.stop()
        self.last = self.start = None
        self.key = None
        self.counters = None
        self.description = ''
        self.hide()

    def update_event(self,ev):
        if self.start is None:
            self.start = self.last = monotonic()
            self.show()
            self.timer.start()
        phase = ev.get('phase') or 'Preparing backup'
        scope = ev.get('scope') or 'Library backup'
        album = ev.get('album')
        self.title.setText('  ·  '.join(v for v in (scope,album,phase) if v))
        key = (scope,album,phase)
        counts = tuple(ev.get(k,0) for k in ('files_done','files_total','bytes_done','bytes_total'))
        if self.key != key or self.counters != counts:
            self.last = monotonic()
        self.key,self.counters = key,counts
        done,files,n,size_total = counts
        total,completed = (size_total,n) if size_total else (files,done)
        self.bar.setRange(0,1000 if total else 0)
        if total:
            self.bar.setValue(min(1000,completed*1000//total))
        self.description = (f'{done}/{files} files  ·  {size(n)} / {size(size_total)}  ·  {completed*100//total}%'
                            if total else 'Waiting for file counts')
        if ev.get('filename'):
            self.description += '  ·  '+ev['filename']
        self.tick()

    def tick(self):
        if self.start is None:
            return
        now = monotonic()
        age = now-self.last
        self.detail.setText(f'{self.description}   |   Elapsed {clock(now-self.start)}   ·   Last progress {int(age)}s ago')
        tint(self.detail,'warning' if age>=30 else 'muted')

    def finish(self):
        self.timer.stop()

