# SPDX-License-Identifier: GPL-3.0-only
"""Controls for the text boxes on the page: the in-place editor and its style bar."""

from __future__ import annotations

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPalette, QTextCursor
from PyQt6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QWidget,
)

from i18n import tr
from tool_dialogs import ColorButton

FAMILIES = ((tr("Senza grazie"), "Sans"), (tr("Con grazie"), "Serif"), (tr("Macchina"), "Monospace"))


class BoxEditor(QTextEdit):
    """Plain text editor laid over the page, looking like the final text."""

    finished = pyqtSignal()  # Esc or Ctrl+Enter

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAcceptRichText(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self.viewport().setAutoFillBackground(False)
        self.setPlaceholderText(tr("Scrivi qui…"))

    def apply_style(self, item, px_per_pt: float) -> None:
        font = QFont(item.family)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        font.setPointSizeF(max(1.0, item.size * px_per_pt * 72.0 / self.logicalDpiY()))
        font.setBold(item.bold)
        if font != self.font():
            self.setFont(font)
            self.document().setDefaultFont(font)  # now, not at the next paint event
        pal = self.palette()
        color = QColor(*item.color)
        if pal.color(QPalette.ColorRole.Text) != color:
            pal.setColor(QPalette.ColorRole.Text, color)
            pal.setColor(QPalette.ColorRole.Base, Qt.GlobalColor.transparent)
            pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(130, 130, 130))
            self.setPalette(pal)

    def fit_height(self, width: int) -> int:
        """Height needed by the text at this width: the box grows while typing."""
        self.document().setTextWidth(width)
        return max(8, int(self.document().size().height() + 0.99))

    def keyPressEvent(self, event) -> None:  # noqa: N802
        ctrl = event.modifiers() & Qt.KeyboardModifier.ControlModifier
        enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if event.key() == Qt.Key.Key_Escape or (ctrl and enter):
            self.finished.emit()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()  # the wheel scrolls the page


def make_field_editor(field, parent: QWidget) -> QWidget:
    """Editor laid over a text field of a form."""
    if field.multiline:
        ed = QPlainTextEdit(field.value, parent)
        ed.moveCursor(QTextCursor.MoveOperation.End)
    else:
        ed = QLineEdit(parent)
        if field.max_len:
            ed.setMaxLength(field.max_len)
        if field.password:
            ed.setEchoMode(QLineEdit.EchoMode.Password)
        ed.setText(field.value)
    ed.setStyleSheet(
        "QLineEdit, QPlainTextEdit { background: #ffffff; color: #000000;"
        " border: 2px solid #0088ff; padding: 0px; }"
    )
    return ed


def field_editor_text(editor: QWidget) -> str:
    return editor.toPlainText() if isinstance(editor, QPlainTextEdit) else editor.text()


class TextBar(QFrame):
    """Small floating bar with the style of the selected box."""

    style_changed = pyqtSignal(dict)
    delete_clicked = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("textBar")
        self.setAutoFillBackground(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)
        self.combo_family = QComboBox()
        for label, family in FAMILIES:
            self.combo_family.addItem(label, family)
        self.spin_size = QDoubleSpinBox()
        self.spin_size.setRange(4, 200)
        self.spin_size.setDecimals(1)
        self.spin_size.setSuffix(" pt")
        self.btn_bold = QPushButton("G")
        self.btn_bold.setCheckable(True)
        self.btn_bold.setFixedWidth(30)
        self.btn_bold.setToolTip(tr("Grassetto"))
        bold = self.btn_bold.font()
        bold.setBold(True)
        self.btn_bold.setFont(bold)
        self.btn_color = ColorButton((0, 0, 0))
        self.btn_color.setToolTip(tr("Colore del testo"))
        btn_delete = QPushButton(tr("Elimina"))
        for w in (self.combo_family, self.spin_size, self.btn_bold, self.btn_color, btn_delete):
            lay.addWidget(w)
        self.combo_family.currentIndexChanged.connect(self._emit_style)
        self.spin_size.valueChanged.connect(self._emit_style)
        self.btn_bold.toggled.connect(self._emit_style)
        self.btn_color.rgb_changed.connect(self._emit_style)
        btn_delete.clicked.connect(self.delete_clicked.emit)

    def set_style(self, item) -> None:
        for w in (self.combo_family, self.spin_size, self.btn_bold, self.btn_color):
            w.setVisible(not item.image)
        if item.image:
            return
        with (
            QSignalBlocker(self.combo_family),
            QSignalBlocker(self.spin_size),
            QSignalBlocker(self.btn_bold),
        ):
            self.combo_family.setCurrentIndex(max(0, self.combo_family.findData(item.family)))
            self.spin_size.setValue(item.size)
            self.btn_bold.setChecked(item.bold)
            self.btn_color.set_rgb(tuple(item.color))

    def _emit_style(self, *_args) -> None:
        self.style_changed.emit(
            {
                "family": self.combo_family.currentData(),
                "size": self.spin_size.value(),
                "bold": self.btn_bold.isChecked(),
                "color": self.btn_color.rgb,
            }
        )

    def mousePressEvent(self, event) -> None:  # noqa: N802
        event.accept()  # clicks between the controls must not reach the page
