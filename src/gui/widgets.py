"""Common controls and OMNIWOLF palette for the desktop workstation."""
from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                               QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

STYLE = """
QWidget { color:#e8edf4; background:#10121a; font:14px "Inter","Noto Sans",sans-serif; }
QWidget#shell { border-top:3px solid @accent; }
QWidget[layoutBox="true"] { background:transparent; }
QFrame#head, QFrame#footer { background:#141721; border-bottom:1px solid @header; }
QFrame#panel { background:#171a24; border:1px solid #353b4d; border-radius:5px; }
QFrame#panel QLabel, QFrame#head QLabel, QFrame#footer QLabel { background:transparent; }
QLabel#brand { color:@accent; font-size:19px; font-weight:750; letter-spacing:3px; }
QLabel#title { color:@header; font-size:27px; font-weight:700; }
QLabel#sub { color:@accent; font-weight:600; }
QLabel#muted { color:@muted; font-size:12px; }
QLabel#section { color:@gold; font-size:16px; font-weight:700; }
QLabel#warning { color:@warning; background:#29261f; border-left:3px solid @warning; padding:7px; }
QLabel#message { color:@warning; }
QPushButton, QToolButton { background:#202431; border:1px solid #464e64; border-radius:4px; padding:6px 11px; min-height:20px; }
QPushButton:hover, QToolButton:hover { background:#2e3445; border-color:@accent; }
QPushButton:pressed { background:#374357; }
QPushButton:focus, QLineEdit:focus, QComboBox:focus, QTreeWidget:focus { border:1px solid @accent; }
QPushButton#primary, QPushButton:checked { background:@accent; color:#0e1920; border:1px solid @accent; font-weight:700; }
QPushButton#secondary { color:@header; }
QPushButton:disabled, QPushButton#primary:disabled, QLineEdit:disabled { color:#868c9e; background:#191c26; border-color:#333847; }
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTreeWidget, QTableWidget, QListView { background:#10131b; border:1px solid #434b5f; border-radius:3px; padding:5px 8px; selection-background-color:#31525d; }
QLineEdit[changed="true"] { border-left:3px solid @accent; }
QComboBox { min-height:20px; }
QComboBox::drop-down { width:22px; }
QHeaderView::section { background:#242039; color:@gold; padding:5px; border:0; }
QTreeWidget::item { min-height:27px; }
QProgressBar { border:0; background:#323644; border-radius:3px; max-height:8px; }
QScrollBar:vertical { background:#151822; width:8px; }
QScrollBar::handle:vertical { background:#515a72; min-height:24px; border-radius:3px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0px; }
QLabel[tone="success"] { color:@success; }
QLabel[tone="warning"] { color:@warning; }
QLabel[tone="error"] { color:@error; }
QLabel[tone="accent"] { color:@accent; }
QProgressBar#overallProgress::chunk { background:@header; }
QProgressBar[tone="success"]::chunk { background:@success; }
QProgressBar::chunk { background:@accent; border-radius:3px; }
QScrollArea, QStackedWidget { border:0; }
QMenu::item { padding:7px 16px; }
QMenu::item:selected { background:#333948; }
"""

def label(text='', role='', wrap=False):
    result = QLabel(text)
    result.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        result.setObjectName(role)
    result.setWordWrap(wrap)
    return result


def button(text, handler, role=''):
    result = QPushButton(text)
    result.setObjectName(role)
    result.clicked.connect(lambda _checked=False: handler())
    return result


def box(horizontal=False, role=None, margin=0):
    widget = QFrame() if role else QWidget()
    if role:
        widget.setObjectName(role)
    else:
        widget.setProperty("layoutBox",True)
    layout = QHBoxLayout(widget) if horizontal else QVBoxLayout(widget)
    layout.setContentsMargins(margin, margin, margin, margin)
    layout.setSpacing(8)
    return widget, layout


def scroll(body):
    widget = QScrollArea()
    widget.setWidgetResizable(True)
    widget.setWidget(body)
    return widget


def dialog_text(parent, title, content):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    layout = QVBoxLayout(dlg)
    view = QPlainTextEdit()
    view.setPlainText(content)
    view.setReadOnly(True)
    layout.addWidget(view)
    layout.addWidget(button('Close', dlg.accept))
    dlg.resize(760,480)
    dlg.exec()


class Cover(QPushButton):
    def __init__(self, size=182):
        super().__init__()
        self.size_px = size
        self.image = QPixmap()
        self.setFixedSize(size,size)
        self.setAccessibleName('Open album cover')
        self.clicked.connect(self.enlarge)
        self.set_art(None)

    def set_art(self, data):
        self.image = QPixmap()
        if data and self.image.loadFromData(data):
            self.setIcon(QIcon(self.image))
            self.setIconSize(QSize(self.size_px-6,self.size_px-6))
            self.setText('')
            self.setEnabled(True)
        else:
            self.setIcon(QIcon())
            self.setText('Cover missing')
            self.setEnabled(False)

    def enlarge(self):
        if self.image.isNull():
            return
        dlg = QDialog(self)
        dlg.setWindowTitle('Album cover')
        view = QLabel()
        maximum = self.screen().availableGeometry().size() * .83
        view.setPixmap(self.image.scaled(maximum, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))
        layout = QVBoxLayout(dlg)
        layout.addWidget(view, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(button('Close',dlg.accept))
        dlg.exec()

