# SPDX-License-Identifier: GPL-3.0-only
"""Small UI building blocks for Kolumella: icons, brief messages, start page, preferences."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path

from PyQt6.QtCore import QEventLoop, QPointF, QRectF, QSettings, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from i18n import tr


# --- Preferences (window layout only: no file names or folders) ---


def settings() -> QSettings:
    return QSettings("Kolumella", "Kolumella")


def adopt_old_settings() -> None:
    """Take over the window layout saved when the app was called LitePDF, then delete it."""
    old = QSettings("LitePDF", "LitePDF")
    path = Path(old.fileName())
    if not path.is_file():
        return
    current = settings()
    keep = {
        k: old.value(k)
        for k in ("geometry", "windowState")
        if old.contains(k) and not current.contains(k)
    }
    if keep:
        save_settings(keep)
    try:
        path.unlink()
        path.parent.rmdir()
    except OSError:
        pass


def save_settings(values: dict) -> None:
    s = settings()
    for key, value in values.items():
        if value is None:
            s.remove(key)
        else:
            s.setValue(key, value)
    s.sync()
    try:
        os.chmod(s.fileName(), 0o600)  # only for this user
    except OSError:
        pass


# --- Waiting cursor ---


@contextmanager
def busy():
    """Show the waiting cursor during a slow operation."""
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    try:
        yield
    finally:
        QApplication.restoreOverrideCursor()


class _WorkingDialog(QDialog):
    """Shown while a task runs: it blocks the window and closes only when the task ends."""

    def __init__(self, text: str, thread: threading.Thread, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Kolumella")
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.addWidget(QLabel(text))
        bar = QProgressBar()
        bar.setRange(0, 0)
        bar.setTextVisible(False)
        bar.setMinimumWidth(260)
        lay.addWidget(bar)
        self._thread = thread
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._check)
        self._timer.start(40)

    def _check(self) -> None:
        if not self._thread.is_alive():
            self._timer.stop()
            self.accept()

    def reject(self) -> None:  # Esc or the close button must not hide a running task
        pass


_running = 0


def task_running() -> bool:
    return _running > 0


def run_task(parent: QWidget | None, text: str, func):
    """Run `func` in the background while the window stays alive but blocked.
    Returns its result, or raises its exception."""
    global _running
    result: dict = {}

    def work() -> None:
        try:
            result["value"] = func()
        except BaseException as e:  # handed over to the caller below
            result["error"] = e

    thread = threading.Thread(target=work, daemon=True)
    _running += 1
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        thread.start()
        thread.join(0.25)  # quick tasks end here, without a flashing dialog
        if thread.is_alive():
            _WorkingDialog(text, thread, parent).exec()
        thread.join()
    finally:
        _running -= 1
        QApplication.restoreOverrideCursor()
    if "error" in result:
        raise result["error"]
    return result.get("value")


# --- Icons drawn in code: no files to ship, always in the theme's text color ---


def _draw_icon(p: QPainter, name: str) -> None:
    """Draw `name` on a 24x24 grid with the current pen."""

    def poly(*pts, close: bool = False) -> None:
        path = QPainterPath(QPointF(*pts[0]))
        for pt in pts[1:]:
            path.lineTo(QPointF(*pt))
        if close:
            path.closeSubpath()
        p.drawPath(path)

    if name == "open":
        poly((3, 19), (3, 5), (9, 5), (11, 8), (20, 8), (20, 11))
        poly((3, 19), (6.5, 11), (22, 11), (18.5, 19), close=True)
    elif name == "save":
        poly((4, 4), (16.5, 4), (20, 7.5), (20, 20), (4, 20), close=True)
        poly((8, 4), (8, 9), (15, 9), (15, 4))
        poly((7.5, 20), (7.5, 13.5), (16.5, 13.5), (16.5, 20))
    elif name in ("undo", "redo"):
        if name == "redo":
            p.translate(24, 0)
            p.scale(-1, 1)
        poly((8, 4.5), (3.5, 9), (8, 13.5))
        path = QPainterPath(QPointF(3.5, 9))
        path.lineTo(14.5, 9)
        path.arcTo(QRectF(9.5, 9, 10, 10), 90, -180)
        path.lineTo(9, 19)
        p.drawPath(path)
    elif name == "search":
        p.drawEllipse(QRectF(4, 4, 12, 12))
        poly((14.5, 14.5), (20.5, 20.5))
    elif name == "whiteout":  # eraser
        poly((3.5, 14.5), (13, 5), (20, 12), (12.5, 19.5), (8.5, 19.5), close=True)
        poly((8.2, 9.8), (15.2, 16.8))
        poly((12.5, 19.5), (21, 19.5))
    elif name == "crop":
        poly((7, 2.5), (7, 17), (21.5, 17))
        poly((2.5, 7), (17, 7), (17, 21.5))
    elif name == "text":
        poly((5, 8), (5, 5), (19, 5), (19, 8))
        poly((12, 5), (12, 19.5))
        poly((9, 19.5), (15, 19.5))
    elif name in ("rotate_left", "rotate_right"):
        if name == "rotate_left":
            p.translate(24, 0)
            p.scale(-1, 1)
        path = QPainterPath()
        rect = QRectF(4.5, 5, 15, 15)
        path.arcMoveTo(rect, 40)
        path.arcTo(rect, 40, 290)
        p.drawPath(path)
        poly((18.8, 2.8), (18.4, 8.2), (13, 7.8))


def make_icon(name: str, color: QColor, size: int = 20) -> QIcon:
    icon = QIcon()
    for ratio in (1.0, 2.0):
        pm = QPixmap(int(size * ratio), int(size * ratio))
        pm.setDevicePixelRatio(ratio)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.scale(size / 24.0, size / 24.0)
        pen = QPen(color, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        _draw_icon(p, name)
        p.end()
        icon.addPixmap(pm)
    return icon


# --- Widgets ---


class Toast(QLabel):
    """Brief message over the page. It never takes clicks and disappears by itself."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setStyleSheet(
            "QLabel { background-color: rgba(20, 22, 26, 235); color: #ffffff;"
            " border: 1px solid #5a606c; border-radius: 8px; padding: 8px 16px; }"
        )
        self._full = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(2800)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def show_message(self, text: str) -> None:
        self._full = text
        self.reposition()
        self.show()
        self.raise_()
        self._timer.start()

    def reposition(self) -> None:
        area = self.parentWidget().rect()
        room = max(120, area.width() - 80)
        self.setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideMiddle, room))
        self.adjustSize()
        self.move((area.width() - self.width()) // 2, area.height() - self.height() - 24)


class PlacementBar(QFrame):
    """Bar shown at the top while the signature box is being placed on the page."""

    confirmed = pyqtSignal()
    cancelled = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("placementBar")
        self.setStyleSheet(
            "#placementBar { background-color: #14161a; border: 1px solid #3399ff;"
            " border-radius: 8px; } #placementBar QLabel { color: #ffffff; }"
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 10, 8)
        self.label = QLabel()
        self.btn_ok = QPushButton(tr("Usa questa posizione"))
        self.btn_ok.clicked.connect(self.confirmed.emit)
        btn_cancel = QPushButton(tr("Annulla"))
        btn_cancel.clicked.connect(self.cancelled.emit)
        for w in (self.label, self.btn_ok, btn_cancel):
            lay.addWidget(w)
        self.hide()

    def set_ready(self, ready: bool) -> None:
        self.label.setText(
            tr("Sposta o ridimensiona il riquadro, poi conferma")
            if ready
            else tr("Vai alla pagina giusta e disegna il riquadro della firma")
        )
        self.btn_ok.setEnabled(ready)
        self.reposition()

    def reposition(self) -> None:
        self.adjustSize()
        self.move((self.parentWidget().width() - self.width()) // 2, 12)


class ElidedLabel(QLabel):
    """One-line plain text label that shortens its text instead of forcing its width."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self._full = text
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setText(text)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.setText(
            self.fontMetrics().elidedText(
                self._full, Qt.TextElideMode.ElideRight, self.contentsRect().width()
            )
        )


class FullCellDelegate(QStyledItemDelegate):
    """Make each item fill its grid cell, so its content is centered."""

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        grid = self.parent().gridSize()
        return QSize(grid.width() - 8, grid.height() - 8)


class StartPage(QWidget):
    """What you see with no document open: the open button."""

    open_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("startPage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "#startPage { background-color: #2a2c30; }"
            "#startPage QLabel { color: #c9ced8; }"
            "#startPage QPushButton { background-color: #1976d2; color: white; border: none;"
            " border-radius: 5px; font-weight: bold; padding: 10px 26px; }"
            "#startPage QPushButton:hover, #startPage QPushButton:focus"
            " { background-color: #1e88e5; }"
        )
        outer = QVBoxLayout(self)
        outer.addStretch(2)

        self.btn_open = QPushButton(tr("Apri PDF…"))
        self.btn_open.clicked.connect(self.open_requested.emit)
        outer.addWidget(self.btn_open, 0, Qt.AlignmentFlag.AlignHCenter)

        hint = QLabel(tr("oppure trascina qui un PDF, un'immagine o un documento"))
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(hint)
        outer.addStretch(3)
