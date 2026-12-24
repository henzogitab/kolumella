# SPDX-License-Identifier: GPL-3.0-only
"""Dialogs for page numbers, stamps, extraction, images, password and metadata."""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from i18n import tr

RangeParser = Callable[[str, int], list[int]]


class _ToolDialog(QDialog):
    """Dialog with Italian buttons; `problem` blocks the confirmation with a message."""

    def __init__(self, title: str, ok_text: str, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(400)
        self.body = QVBoxLayout(self)
        self.buttons = QDialogButtonBox()
        self.btn_ok = self.buttons.addButton(ok_text, QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_ok.setDefault(True)
        self.buttons.addButton(tr("Annulla"), QDialogButtonBox.ButtonRole.RejectRole)
        self.buttons.accepted.connect(self._confirm)
        self.buttons.rejected.connect(self.reject)

    def finish(self) -> None:
        self.body.addWidget(self.buttons)

    def problem(self) -> str:
        return ""

    def _confirm(self) -> None:
        msg = self.problem()
        if msg:
            QMessageBox.warning(self, self.windowTitle(), msg)
        else:
            self.accept()


class PageChoice(QGroupBox):
    """All pages, the selected ones, or a range."""

    def __init__(self, total: int, selected: list[int], parser: RangeParser) -> None:
        super().__init__(tr("Pagine"))
        self._total, self._selected, self._parser = total, selected, parser
        lay = QVBoxLayout(self)
        self.rb_all = QRadioButton(tr("Tutte ({total})").format(total=total))
        if len(selected) == 1:
            label = tr("Solo pagina corrente (pag. {page})").format(page=selected[0] + 1)
        else:
            label = tr("Pagine selezionate ({n})").format(n=len(selected))
        self.rb_sel = QRadioButton(label)
        self.rb_sel.setEnabled(bool(selected))
        self.rb_range = QRadioButton(tr("Intervallo:"))
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(tr("es. 1, 3-5"))
        self.edit.setEnabled(False)
        self.rb_range.toggled.connect(self.edit.setEnabled)
        self.rb_all.setChecked(True)
        row = QHBoxLayout()
        row.addWidget(self.rb_range)
        row.addWidget(self.edit, 1)
        lay.addWidget(self.rb_all)
        lay.addWidget(self.rb_sel)
        lay.addLayout(row)

    def indices(self) -> list[int]:
        if self.rb_all.isChecked():
            return list(range(self._total))
        if self.rb_sel.isChecked():
            return list(self._selected)
        try:
            return self._parser(self.edit.text(), self._total)
        except ValueError:
            return []

    def problem(self) -> str:
        return "" if self.indices() else tr("Inserisci un intervallo valido (es. 1, 3-5).")


class ColorButton(QPushButton):
    rgb_changed = pyqtSignal(tuple)

    def __init__(self, rgb: tuple[int, int, int]) -> None:
        super().__init__()
        self.clicked.connect(self._choose)
        self.set_rgb(rgb)

    def set_rgb(self, rgb: tuple[int, int, int]) -> None:
        self.rgb = rgb
        code = "#{:02X}{:02X}{:02X}".format(*rgb)
        luma = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
        self.setText(code)
        self.setStyleSheet(
            f"QPushButton {{ background-color: {code}; color: {'#111' if luma > 140 else '#fff'};"
            " border: 1px solid #888; border-radius: 4px; padding: 4px 12px; }"
        )

    def _choose(self) -> None:
        c = QColorDialog.getColor(QColor(*self.rgb), self, tr("Scegli colore"))
        if c.isValid():
            self.set_rgb((c.red(), c.green(), c.blue()))
            self.rgb_changed.emit(self.rgb)


class NumbersDialog(_ToolDialog):
    def __init__(self, choice: PageChoice, existing: int, parent: QWidget | None = None) -> None:
        super().__init__(tr("Numeri di pagina"), tr("Applica"), parent)
        self.choice = choice
        self.remove_requested = False
        self.body.addWidget(choice)
        form = QFormLayout()
        self.combo_format = QComboBox()
        for label, template in (
            ("1", "{n}"),
            ("1 / 10", "{n} / {tot}"),
            (tr("Pagina 1"), tr("Pagina {n}")),
            (tr("Pagina 1 di 10"), tr("Pagina {n} di {tot}")),
        ):
            self.combo_format.addItem(label, template)
        self.combo_pos = QComboBox()
        for label, pos in (
            (tr("In basso al centro"), "bottom_center"),
            (tr("In basso a destra"), "bottom_right"),
            (tr("In basso a sinistra"), "bottom_left"),
            (tr("In alto al centro"), "top_center"),
            (tr("In alto a destra"), "top_right"),
            (tr("In alto a sinistra"), "top_left"),
        ):
            self.combo_pos.addItem(label, pos)
        self.spin_first = QSpinBox()
        self.spin_first.setRange(1, 99999)
        self.spin_size = QSpinBox()
        self.spin_size.setRange(6, 36)
        self.spin_size.setValue(10)
        self.spin_size.setSuffix(" pt")
        form.addRow(tr("Formato:"), self.combo_format)
        form.addRow(tr("Posizione:"), self.combo_pos)
        form.addRow(tr("Inizia da:"), self.spin_first)
        form.addRow(tr("Dimensione:"), self.spin_size)
        self.body.addLayout(form)
        _add_remove_button(self, tr("Rimuovi numeri"), existing)
        self.finish()

    def problem(self) -> str:
        return self.choice.problem()


class StampDialog(_ToolDialog):
    def __init__(self, choice: PageChoice, existing: int, parent: QWidget | None = None) -> None:
        super().__init__(tr("Timbro"), tr("Applica"), parent)
        self.choice = choice
        self.remove_requested = False
        self.body.addWidget(choice)
        form = QFormLayout()
        self.combo_text = QComboBox()
        self.combo_text.setEditable(True)
        self.combo_text.addItems([tr("BOZZA"), tr("COPIA"), tr("RISERVATO"), tr("ANNULLATO"), tr("APPROVATO")])
        self.combo_place = QComboBox()
        self.combo_place.addItem(tr("Grande in diagonale"), True)
        self.combo_place.addItem(tr("Piccolo in alto a destra"), False)
        self.btn_color = ColorButton((200, 30, 30))
        self.spin_opacity = QSpinBox()
        self.spin_opacity.setRange(5, 100)
        self.spin_opacity.setValue(25)
        self.spin_opacity.setSuffix(" %")
        form.addRow(tr("Testo:"), self.combo_text)
        form.addRow(tr("Posizione:"), self.combo_place)
        form.addRow(tr("Colore:"), self.btn_color)
        form.addRow(tr("Opacità:"), self.spin_opacity)
        self.body.addLayout(form)
        _add_remove_button(self, tr("Rimuovi timbri"), existing)
        self.finish()

    def problem(self) -> str:
        if not self.combo_text.currentText().strip():
            return tr("Scrivi il testo del timbro.")
        return self.choice.problem()


def _add_remove_button(dlg, label: str, existing: int) -> None:
    if not existing:
        return
    btn = dlg.buttons.addButton(f"{label} ({existing})", QDialogButtonBox.ButtonRole.ResetRole)

    def remove() -> None:
        dlg.remove_requested = True
        dlg.accept()

    btn.clicked.connect(remove)


class ExtractDialog(_ToolDialog):
    def __init__(self, choice: PageChoice, parent: QWidget | None = None) -> None:
        super().__init__(tr("Estrai o dividi pagine"), tr("Continua…"), parent)
        self.choice = choice
        self.body.addWidget(choice)
        box = QGroupBox(tr("Risultato"))
        lay = QVBoxLayout(box)
        self.rb_one = QRadioButton(tr("Un solo PDF con queste pagine"))
        self.rb_split = QRadioButton(tr("Un PDF ogni"))
        self.rb_one.setChecked(True)
        self.spin_every = QSpinBox()
        self.spin_every.setRange(1, 9999)
        self.spin_every.setEnabled(False)
        self.rb_split.toggled.connect(self.spin_every.setEnabled)
        row = QHBoxLayout()
        row.addWidget(self.rb_split)
        row.addWidget(self.spin_every)
        row.addWidget(QLabel(tr("pagine")))
        row.addStretch()
        lay.addWidget(self.rb_one)
        lay.addLayout(row)
        self.body.addWidget(box)
        self.body.addWidget(QLabel(tr("Il documento aperto non cambia.")))
        self.finish()

    def problem(self) -> str:
        return self.choice.problem()

    def groups(self) -> list[list[int]]:
        idx = self.choice.indices()
        n = len(idx) if self.rb_one.isChecked() else self.spin_every.value()
        return [idx[i : i + n] for i in range(0, len(idx), n)]


class ImagesDialog(_ToolDialog):
    def __init__(self, choice: PageChoice, parent: QWidget | None = None) -> None:
        super().__init__(tr("Esporta come immagini"), tr("Scegli cartella…"), parent)
        self.choice = choice
        self.body.addWidget(choice)
        form = QFormLayout()
        self.combo_format = QComboBox()
        self.combo_format.addItem(tr("PNG (nitido, senza perdite)"), ".png")
        self.combo_format.addItem(tr("JPG (file più piccoli)"), ".jpg")
        self.combo_dpi = QComboBox()
        for dpi in (100, 150, 200, 300):
            self.combo_dpi.addItem(f"{dpi} DPI", dpi)
        self.combo_dpi.setCurrentIndex(1)
        form.addRow(tr("Formato:"), self.combo_format)
        form.addRow(tr("Risoluzione:"), self.combo_dpi)
        self.body.addLayout(form)
        self.finish()

    def problem(self) -> str:
        return self.choice.problem()


class PasswordDialog(_ToolDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(tr("Salva copia protetta"), tr("Continua…"), parent)
        self.body.addWidget(
            QLabel(tr("Per aprire la copia servirà questa password.\nSe la dimentichi non è recuperabile."))
        )
        form = QFormLayout()
        self.edit1, self.edit2 = QLineEdit(), QLineEdit()
        for e in (self.edit1, self.edit2):
            e.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Password:", self.edit1)
        form.addRow(tr("Ripeti password:"), self.edit2)
        self.body.addLayout(form)
        self.finish()

    def problem(self) -> str:
        if not self.edit1.text():
            return tr("Inserisci una password.")
        if self.edit1.text() != self.edit2.text():
            return tr("Le due password non coincidono.")
        return ""

    def password(self) -> str:
        return self.edit1.text()


class MetadataDialog(_ToolDialog):
    def __init__(self, entries: list[tuple[str, str]], parent: QWidget | None = None) -> None:
        super().__init__(tr("Rimuovi metadati"), tr("Rimuovi"), parent)
        view = QPlainTextEdit("\n".join(f"{k}: {v}" for k, v in entries) or tr("Nessun dato generale."))
        view.setReadOnly(True)
        view.setMaximumHeight(150)
        self.body.addWidget(QLabel(tr("Dati del documento:")))
        self.body.addWidget(view)
        note = QLabel(
            tr("Verranno esclusi dal prossimo salvataggio, insieme ai metadati nascosti di pagine e "
            "immagini. Non vengono toccati i segnalibri, il testo e i dati interni alle foto JPEG.")
        )
        note.setWordWrap(True)
        self.body.addWidget(note)
        self.finish()
