# SPDX-License-Identifier: GPL-3.0-only
"""Main window for Kolumella with Whiteout panel, Grid view, unified Insert, and Page Normalization."""

from __future__ import annotations

import tempfile
from pathlib import Path

from PyQt6.QtCore import QEvent, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPalette,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from canvas import PageCanvas, PageScrollArea, ToolMode
from file_utils import atomic_write_bytes
from i18n import saved_language, tr
from pdf_engine import (
    IMAGE_EXTS,
    OFFICE_EXTS,
    TEXT_EXTS,
    ApplyMode,
    CompressPreset,
    ExportMode,
    PasswordRequiredError,
    PDFDocumentModel,
    SearchMatch,
    WhiteoutShape,
    compress_pdf_file,
    prepare_image,
)
from tool_dialogs import (
    ExtractDialog,
    ImagesDialog,
    MetadataDialog,
    NumbersDialog,
    PageChoice,
    PasswordDialog,
    StampDialog,
)
from ui_helpers import (
    ElidedLabel,
    FullCellDelegate,
    PlacementBar,
    StartPage,
    Toast,
    adopt_old_settings,
    busy,
    make_icon,
    run_task,
    save_settings,
    settings,
    task_running,
)

THUMB_STALE_ROLE = Qt.ItemDataRole.UserRole + 1  # True: the thumbnail must be redrawn

ALL_SUPPORTED_EXTS = {".pdf"} | IMAGE_EXTS | OFFICE_EXTS | TEXT_EXTS

VERSION = "0.9.0"

FILE_FILTER_ALL = (
    tr("Tutti i formati supportati (*.pdf *.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff "
    "*.docx *.doc *.odt *.rtf *.txt *.md *.html *.htm *.xlsx *.pptx);;"
    "File PDF (*.pdf);;"
    "Immagini (*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff);;"
    "Documenti Office / Testo (*.docx *.doc *.odt *.rtf *.txt *.md *.html *.htm);;"
    "Tutti i file (*)")
)


def _pt_to_mm_str(w_pt: float, h_pt: float) -> str:
    w_mm = round(w_pt * 25.4 / 72.0)
    h_mm = round(h_pt * 25.4 / 72.0)
    return f"{w_mm}×{h_mm} mm"


def _fmt_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    return f"{num / (1024 * 1024):.2f} MB"


def _parse_page_ranges(text: str, max_pages: int) -> list[int]:
    """Parse 1-based page ranges like '1, 3-5, 8' into sorted unique 0-based indices."""
    indices: set[int] = set()
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_s, b_s = part.split("-", 1)
            a, b = int(a_s.strip()), int(b_s.strip())
            lo, hi = min(a, b), max(a, b)
            for p in range(lo, hi + 1):
                if 1 <= p <= max_pages:
                    indices.add(p - 1)
        else:
            p = int(part)
            if 1 <= p <= max_pages:
                indices.add(p - 1)
    return sorted(indices)


class ThumbnailListWidget(QListWidget):
    """Compact left sidebar page thumbnail list with drag-and-drop reordering."""

    order_changed = pyqtSignal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setFlow(QListWidget.Flow.TopToBottom)
        self.setWrapping(False)
        self.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.setMovement(QListWidget.Movement.Snap)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setIconSize(QSize(120, 160))
        self.setGridSize(QSize(150, 200))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setItemDelegate(FullCellDelegate(self))
        self.setMinimumWidth(100)
        self.setStyleSheet(
            "QListWidget { background-color: #2a2c30; color: #e6e9ef; border: none; }"
            "QListWidget::item { border: 1px solid #484c56; border-radius: 6px;"
            " background-color: #35383f; margin: 4px; padding: 4px; }"
            "QListWidget::item:selected { background-color: #2f4b6e; border: 2px solid #3399ff; }"
        )

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # One cell as wide as the column keeps the thumbnails centered
        cell = QSize(max(100, self.viewport().width()), 206)
        if cell != self.gridSize():
            self.setGridSize(cell)

    def dropEvent(self, event) -> None:  # noqa: N802
        super().dropEvent(event)
        new_ids = [
            self.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.count())
        ]
        self.order_changed.emit(new_ids)


class PageGridWidget(QListWidget):
    """Large right-pane thumbnail grid for visual inspection and drag-and-drop reordering."""

    order_changed = pyqtSignal(list)
    page_activated = pyqtSignal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setFlow(QListWidget.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.setMovement(QListWidget.Movement.Snap)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setIconSize(QSize(190, 250))
        self.setGridSize(QSize(225, 305))
        self.setSpacing(12)
        self.setStyleSheet(
            "QListWidget { background-color: #2a2c30; color: #e6e9ef; border: none; padding: 12px; }"
            "QListWidget::item { background-color: #35383f; border: 1px solid #484c56; border-radius: 6px; padding: 6px; }"
            "QListWidget::item:selected { background-color: #2f4b6e; border: 2px solid #3399ff; }"
        )
        self.itemDoubleClicked.connect(lambda item: self.page_activated.emit(self.row(item)))
        self._drag_source_rows: list[int] = []

    def selected_rows(self) -> list[int]:
        return sorted(self.row(it) for it in self.selectedItems())

    def startDrag(self, supportedActions) -> None:  # noqa: N802
        rows = self.selected_rows()
        if not rows and self.currentRow() >= 0:
            rows = [self.currentRow()]
        self._drag_source_rows = rows
        super().startDrag(supportedActions)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        if event.source() is not self or self.count() < 2:
            event.ignore()
            return

        src_rows = list(self._drag_source_rows) if self._drag_source_rows else self.selected_rows()
        self._drag_source_rows = []
        src_rows = sorted(r for r in src_rows if 0 <= r < self.count())
        if not src_rows:
            event.ignore()
            return

        pos = event.position().toPoint()
        target_item = self.itemAt(pos)
        if target_item is not None:
            dst_row = self.row(target_item)
        else:
            best_row = self.count() - 1
            best_dist = float("inf")
            for i in range(self.count()):
                rect = self.visualItemRect(self.item(i))
                c = rect.center()
                d = (c.x() - pos.x()) ** 2 + (c.y() - pos.y()) ** 2
                if d < best_dist:
                    best_dist = d
                    best_row = i
            dst_row = best_row
            rect = self.visualItemRect(self.item(best_row))
            if pos.x() > rect.center().x() and dst_row < src_rows[0]:
                dst_row = min(self.count() - 1, dst_row + 1)

        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

        if dst_row in src_rows:
            return

        ids = [self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())]
        src_set = set(src_rows)
        moved_ids = [ids[i] for i in src_rows]
        remaining = [ids[i] for i in range(len(ids)) if i not in src_set]
        # Compute insertion index in `remaining`
        insert_pos = sum(1 for i in range(dst_row) if i not in src_set)
        if dst_row > src_rows[-1]:
            insert_pos += 1
        insert_pos = max(0, min(insert_pos, len(remaining)))
        new_ids = remaining[:insert_pos] + moved_ids + remaining[insert_pos:]
        if new_ids == ids:
            return
        QTimer.singleShot(0, lambda order=new_ids: self.order_changed.emit(order))


class InsertDialog(QDialog):
    """Unified dialog to insert PDFs, images, and Office/text documents at a chosen position."""

    def __init__(
        self,
        total_pages: int,
        current_page: int,
        preselected_files: list[Path] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Inserisci file nel PDF"))
        self.setMinimumWidth(480)
        self._total_pages = total_pages
        self._files: list[Path] = list(preselected_files) if preselected_files else []

        layout = QVBoxLayout(self)

        # File selection section
        grp_files = QGroupBox(tr("File da inserire (PDF, Immagini, Word/ODT/TXT/MD/HTML)"))
        fl = QVBoxLayout(grp_files)
        self.file_list = QListWidget()
        self.file_list.setMaximumHeight(130)
        fl.addWidget(self.file_list)

        f_btns = QHBoxLayout()
        btn_add = QPushButton(tr("+ Aggiungi file..."))
        btn_add.clicked.connect(self._pick_files)
        btn_rem = QPushButton(tr("Rimuovi selezionato"))
        btn_rem.clicked.connect(self._remove_selected_file)
        btn_up = QPushButton("↑")
        btn_up.setMaximumWidth(32)
        btn_up.clicked.connect(lambda: self._move_file(-1))
        btn_down = QPushButton("↓")
        btn_down.setMaximumWidth(32)
        btn_down.clicked.connect(lambda: self._move_file(1))
        f_btns.addWidget(btn_add)
        f_btns.addWidget(btn_rem)
        f_btns.addStretch()
        f_btns.addWidget(btn_up)
        f_btns.addWidget(btn_down)
        fl.addLayout(f_btns)

        self.chk_a4 = QCheckBox(tr("Adatta immagini a pagina A4 (altrimenti mantieni proporzioni originali)"))
        self.chk_a4.setChecked(False)
        fl.addWidget(self.chk_a4)
        layout.addWidget(grp_files)

        # Position section
        grp_pos = QGroupBox(tr("Posizione di inserimento"))
        pl = QVBoxLayout(grp_pos)

        row_rel = QHBoxLayout()
        row_rel.addWidget(QLabel(tr("Inserisci:")))
        self.rb_before = QRadioButton(tr("Prima"))
        self.rb_after = QRadioButton(tr("Dopo"))
        self.rb_after.setChecked(True)
        rel_group = QButtonGroup(self)
        rel_group.addButton(self.rb_before)
        rel_group.addButton(self.rb_after)
        row_rel.addWidget(self.rb_before)
        row_rel.addWidget(self.rb_after)
        row_rel.addStretch()
        pl.addLayout(row_rel)

        target_group = QButtonGroup(self)
        self.rb_first = QRadioButton(tr("Pagina iniziale (pag. 1)"))
        self.rb_specific = QRadioButton(tr("Pagina:"))
        self.rb_last = QRadioButton(tr("Ultima pagina (pag. {page})").format(page=max(1, total_pages)))
        target_group.addButton(self.rb_first)
        target_group.addButton(self.rb_specific)
        target_group.addButton(self.rb_last)

        self.spin_page = QSpinBox()
        self.spin_page.setMinimum(1)
        self.spin_page.setMaximum(max(1, total_pages))
        self.spin_page.setValue(max(1, current_page + 1) if current_page >= 0 else 1)

        if total_pages == 0:
            self.rb_last.setChecked(True)
            grp_pos.setEnabled(False)
        elif current_page >= 0:
            self.rb_specific.setChecked(True)
        else:
            self.rb_last.setChecked(True)

        pl.addWidget(self.rb_first)
        row_spec = QHBoxLayout()
        row_spec.addWidget(self.rb_specific)
        row_spec.addWidget(self.spin_page)
        row_spec.addStretch()
        pl.addLayout(row_spec)
        pl.addWidget(self.rb_last)

        self.rb_specific.toggled.connect(self.spin_page.setEnabled)
        self.spin_page.setEnabled(self.rb_specific.isChecked())
        layout.addWidget(grp_pos)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.btn_ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.btn_ok.setText(tr("Inserisci"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._refresh_file_list()

    def _refresh_file_list(self) -> None:
        self.file_list.clear()
        for p in self._files:
            self.file_list.addItem(f"{p.name}  ({p.parent})")
        self.btn_ok.setEnabled(len(self._files) > 0)

    def _pick_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("Seleziona file da inserire"), "", FILE_FILTER_ALL
        )
        for p in paths:
            self._files.append(Path(p))
        self._refresh_file_list()

    def _remove_selected_file(self) -> None:
        row = self.file_list.currentRow()
        if 0 <= row < len(self._files):
            self._files.pop(row)
            self._refresh_file_list()

    def _move_file(self, delta: int) -> None:
        row = self.file_list.currentRow()
        new_row = row + delta
        if 0 <= row < len(self._files) and 0 <= new_row < len(self._files):
            item = self._files.pop(row)
            self._files.insert(new_row, item)
            self._refresh_file_list()
            self.file_list.setCurrentRow(new_row)

    def selected_files(self) -> list[Path]:
        return list(self._files)

    def fit_image_a4(self) -> bool:
        return self.chk_a4.isChecked()

    def insert_index(self) -> int:
        if self._total_pages == 0:
            return 0
        if self.rb_first.isChecked():
            ref = 0
        elif self.rb_last.isChecked():
            ref = self._total_pages - 1
        else:
            ref = max(0, min(self.spin_page.value() - 1, self._total_pages - 1))
        return ref if self.rb_before.isChecked() else ref + 1


class NormalizePagesDialog(QDialog):
    """Dialog to normalize/resize oversized pages to match another page or standard size."""

    def __init__(
        self,
        model: PDFDocumentModel,
        current_page: int,
        selected_indices: list[int] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Normalizza dimensioni pagine"))
        self.setMinimumWidth(440)
        self._model = model
        self._total = len(model.pages)

        layout = QVBoxLayout(self)

        # Target size section
        grp_target = QGroupBox(tr("Dimensione di riferimento"))
        tl = QVBoxLayout(grp_target)

        mc_w, mc_h = model.most_common_page_size()
        self.rb_common = QRadioButton(
            tr("Dimensione più comune nel documento ({size})").format(size=_pt_to_mm_str(mc_w, mc_h))
        )
        self.rb_page = QRadioButton(tr("Adatta alla pagina:"))
        self.rb_standard = QRadioButton(tr("Formato standard:"))

        self.spin_ref_page = QSpinBox()
        self.spin_ref_page.setMinimum(1)
        self.spin_ref_page.setMaximum(max(1, self._total))
        self.spin_ref_page.setValue(min(2, max(1, self._total)))
        self.lbl_ref_size = QLabel()
        self.spin_ref_page.valueChanged.connect(self._update_ref_label)
        self._update_ref_label()

        self.combo_std = QComboBox()
        self.combo_std.addItem("A4 (210×297 mm)", (595.28, 841.89))
        self.combo_std.addItem("A3 (297×420 mm)", (841.89, 1190.55))
        self.combo_std.addItem("A5 (148×210 mm)", (419.53, 595.28))
        self.combo_std.addItem("Letter (216×279 mm)", (612.0, 792.0))

        self.rb_common.setChecked(True)
        tl.addWidget(self.rb_common)

        row_p = QHBoxLayout()
        row_p.addWidget(self.rb_page)
        row_p.addWidget(self.spin_ref_page)
        row_p.addWidget(self.lbl_ref_size)
        row_p.addStretch()
        tl.addLayout(row_p)

        row_s = QHBoxLayout()
        row_s.addWidget(self.rb_standard)
        row_s.addWidget(self.combo_std)
        row_s.addStretch()
        tl.addLayout(row_s)

        self.rb_page.toggled.connect(self.spin_ref_page.setEnabled)
        self.rb_standard.toggled.connect(self.combo_std.setEnabled)
        self.spin_ref_page.setEnabled(False)
        self.combo_std.setEnabled(False)
        layout.addWidget(grp_target)

        # Scope section
        grp_scope = QGroupBox(tr("Pagine da ridimensionare"))
        sl = QVBoxLayout(grp_scope)
        cur_num = max(1, current_page + 1)
        cur_w, cur_h = model.get_page_size(max(0, current_page))
        self.rb_scope_cur = QRadioButton(
            tr("Solo pagina corrente (pag. {cur_num} — {size})").format(cur_num=cur_num, size=_pt_to_mm_str(cur_w, cur_h))
        )
        self.rb_scope_all = QRadioButton(tr("Tutte le pagine ({total})").format(total=self._total))
        self.rb_scope_range = QRadioButton(tr("Intervallo pagine (es. 1, 3-5):"))
        sel_list = sorted(selected_indices) if selected_indices else []
        if len(sel_list) > 1:
            self.edit_range = QLineEdit(", ".join(str(i + 1) for i in sel_list))
            self.edit_range.setEnabled(True)
            self.rb_scope_range.setChecked(True)
        else:
            self.edit_range = QLineEdit(str(cur_num))
            self.edit_range.setEnabled(False)
            self.rb_scope_cur.setChecked(True)
        self.rb_scope_range.toggled.connect(self.edit_range.setEnabled)

        sl.addWidget(self.rb_scope_cur)
        sl.addWidget(self.rb_scope_all)
        row_r = QHBoxLayout()
        row_r.addWidget(self.rb_scope_range)
        row_r.addWidget(self.edit_range)
        sl.addLayout(row_r)
        layout.addWidget(grp_scope)

        # Options
        self.chk_aspect = QCheckBox(tr("Mantieni proporzioni (centra il contenuto senza deformarlo)"))
        self.chk_aspect.setChecked(True)
        self.chk_orient = QCheckBox(tr("Rispetta orientamento verticale/orizzontale di ogni pagina"))
        self.chk_orient.setChecked(True)
        layout.addWidget(self.chk_aspect)
        layout.addWidget(self.chk_orient)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr("Normalizza"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _update_ref_label(self) -> None:
        idx = self.spin_ref_page.value() - 1
        if 0 <= idx < self._total:
            w, h = self._model.get_page_size(idx)
            self.lbl_ref_size.setText(f"({_pt_to_mm_str(w, h)})")

    def target_size(self) -> tuple[float, float]:
        if self.rb_common.isChecked():
            return self._model.most_common_page_size()
        if self.rb_page.isChecked():
            return self._model.get_page_size(self.spin_ref_page.value() - 1)
        return self.combo_std.currentData()

    def target_indices(self, current_page: int) -> list[int]:
        if self.rb_scope_cur.isChecked():
            return [current_page] if 0 <= current_page < self._total else []
        if self.rb_scope_all.isChecked():
            return list(range(self._total))
        return _parse_page_ranges(self.edit_range.text(), self._total)


class CompressDialog(QDialog):
    """Dialog to reduce PDF file size with live size preview before saving."""

    def __init__(
        self,
        source_pdf: Path,
        suggested_output: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Riduci dimensioni PDF (Compressione)"))
        self.setMinimumWidth(460)
        self._source_pdf = source_pdf
        self._suggested_output = suggested_output
        self._orig_size = source_pdf.stat().st_size
        self._cached_preset: CompressPreset | None = None
        self._cached_out: Path | None = None
        self.saved_path: Path | None = None

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        lbl_orig = QLabel(tr("Dimensione attuale del PDF: <b>{size}</b>").format(size=_fmt_bytes(self._orig_size)))
        layout.addWidget(lbl_orig)

        grp = QGroupBox(tr("Livello di compressione"))
        gl = QVBoxLayout(grp)
        self.rb_ebook = QRadioButton(tr("Compatta — 150 DPI (consigliata per Email / PEC / portali)"))
        self.rb_balanced = QRadioButton(tr("Bilanciata — 200 DPI (ottima qualità di lettura e stampa)"))
        self.rb_prepress = QRadioButton(tr("Alta qualità — 300 DPI (riduzione leggera, massima fedeltà)"))
        self.rb_screen = QRadioButton(tr("Massima compressione — 96 DPI (peso minimo possibile)"))
        self.rb_ebook.setChecked(True)
        for rb in (self.rb_ebook, self.rb_balanced, self.rb_prepress, self.rb_screen):
            gl.addWidget(rb)
        layout.addWidget(grp)

        self.lbl_result = QLabel(tr("Clicca 'Anteprima peso' per vedere la dimensione finale prima di salvare."))
        self.lbl_result.setWordWrap(True)
        self.lbl_result.setStyleSheet("padding: 6px; border: 1px solid #555; border-radius: 4px;")
        layout.addWidget(self.lbl_result)

        row_btns = QHBoxLayout()
        self.btn_preview = QPushButton(tr("Anteprima peso"))
        self.btn_preview.clicked.connect(self._run_preview)
        row_btns.addWidget(self.btn_preview)
        row_btns.addStretch()

        btn_cancel = QPushButton(tr("Annulla"))
        btn_cancel.clicked.connect(self.reject)
        row_btns.addWidget(btn_cancel)

        self.btn_save = QPushButton(tr("Salva PDF compresso..."))
        self.btn_save.setDefault(True)
        self.btn_save.setStyleSheet(
            "QPushButton { background-color: #1976d2; color: white; font-weight: bold; padding: 5px 12px; border-radius: 5px; }"
            "QPushButton:hover { background-color: #1e88e5; }"
        )
        self.btn_save.clicked.connect(self._save_compressed)
        row_btns.addWidget(self.btn_save)
        layout.addLayout(row_btns)

    def _selected_preset(self) -> CompressPreset:
        if self.rb_screen.isChecked():
            return "screen"
        if self.rb_balanced.isChecked():
            return "balanced"
        if self.rb_prepress.isChecked():
            return "prepress"
        return "ebook"

    def _ensure_compressed(self) -> Path | None:
        preset = self._selected_preset()
        if self._cached_preset == preset and self._cached_out and self._cached_out.exists():
            return self._cached_out

        if self._cached_out:
            self._cached_out.unlink(missing_ok=True)
            self._cached_out = None

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tmp_out = Path(tf.name)
        try:
            orig_b, new_b = run_task(
                self,
                tr("Compressione in corso…"),
                lambda: compress_pdf_file(self._source_pdf, tmp_out, preset=preset),
            )
        except Exception as e:
            tmp_out.unlink(missing_ok=True)
            QMessageBox.critical(self, tr("Errore compressione"), str(e))
            return None

        self._cached_preset = preset
        self._cached_out = tmp_out
        pct = ((orig_b - new_b) / orig_b * 100.0) if orig_b > 0 else 0.0
        sign = "-" if pct >= 0 else "+"
        self.lbl_result.setText(
            f"<b>{_fmt_bytes(orig_b)}</b>  →  <b>{_fmt_bytes(new_b)}</b>  "
            f"({sign}{abs(pct):.1f}%)"
        )
        return tmp_out

    def _run_preview(self) -> None:
        self.lbl_result.setText(tr("Compressione in corso..."))
        self.repaint()
        self._ensure_compressed()

    def _save_compressed(self) -> None:
        tmp_out = self._ensure_compressed()
        if tmp_out is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Salva PDF compresso"), self._suggested_output, tr("File PDF (*.pdf)")
        )
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        dest = Path(path)
        try:
            atomic_write_bytes(dest, tmp_out.read_bytes())
        except Exception as e:
            QMessageBox.critical(self, tr("Errore salvataggio"), str(e))
            return
        self.saved_path = dest
        self.accept()

    def cleanup(self) -> None:
        if self._cached_out:
            self._cached_out.unlink(missing_ok=True)
            self._cached_out = None


class ExportOptionsDialog(QDialog):
    """Dialog for Save As when there are unapplied whiteouts or user wants global rasterization."""

    def __init__(
        self,
        current_mode: ExportMode,
        current_dpi: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Opzioni di salvataggio PDF"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("Scegli la modalità di salvataggio del PDF:")))

        self.rb_overlay = QRadioButton(
            tr("Standard / Vettoriale (mantiene testo e vettori intatti)")
        )
        self.rb_raster_mod = QRadioButton(
            tr("Rasterizza le pagine con whiteout non ancora applicati")
        )
        self.rb_raster_all = QRadioButton(
            tr("Rasterizza tutto il documento (massima sicurezza)")
        )

        if current_mode == "rasterize_modified":
            self.rb_raster_mod.setChecked(True)
        elif current_mode == "rasterize_all":
            self.rb_raster_all.setChecked(True)
        else:
            self.rb_overlay.setChecked(True)

        layout.addWidget(self.rb_overlay)
        layout.addWidget(self.rb_raster_mod)
        layout.addWidget(self.rb_raster_all)

        form = QFormLayout()
        self.dpi_combo = QComboBox()
        self.dpi_combo.addItem(tr("150 DPI (leggero)"), 150)
        self.dpi_combo.addItem(tr("200 DPI (bilanciato)"), 200)
        self.dpi_combo.addItem(tr("300 DPI (alta qualità)"), 300)
        idx = self.dpi_combo.findData(current_dpi)
        self.dpi_combo.setCurrentIndex(idx if idx >= 0 else 1)
        form.addRow(tr("Risoluzione rasterizzazione:"), self.dpi_combo)
        layout.addLayout(form)

        def _sync_dpi() -> None:
            self.dpi_combo.setEnabled(not self.rb_overlay.isChecked())

        self.rb_overlay.toggled.connect(_sync_dpi)
        self.rb_raster_mod.toggled.connect(_sync_dpi)
        self.rb_raster_all.toggled.connect(_sync_dpi)
        _sync_dpi()

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected_mode(self) -> ExportMode:
        if self.rb_raster_mod.isChecked():
            return "rasterize_modified"
        if self.rb_raster_all.isChecked():
            return "rasterize_all"
        return "overlay"

    def selected_dpi(self) -> int:
        return int(self.dpi_combo.currentData())


class WhiteoutPanel(QWidget):
    """Self-contained panel with all Whiteout controls: shape, live pick color, mode, and Apply."""

    tool_selected = pyqtSignal(str)  # "rect" | "polygon" | "select" | "eyedropper"
    color_dialog_requested = pyqtSignal()
    outlines_toggled = pyqtSignal(bool)
    apply_requested = pyqtSignal(str, int)  # mode ("overlay"|"rasterize"), dpi
    delete_selected_requested = pyqtSignal()
    clear_drafts_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(250)
        self.setMaximumWidth(300)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # 1. Shape / Tool
        grp_shape = QGroupBox(tr("Strumento di disegno"))
        sl = QVBoxLayout(grp_shape)

        self.btn_rect = QPushButton(tr("Rettangolo"))
        self.btn_rect.setCheckable(True)
        self.btn_rect.setChecked(True)
        self.btn_poly = QPushButton(tr("Poligono vettoriale (punti)"))
        self.btn_poly.setCheckable(True)
        self.btn_select = QPushButton(tr("Seleziona / Sposta bozza"))
        self.btn_select.setCheckable(True)

        self.tool_group = QButtonGroup(self)
        self.tool_group.setExclusive(True)
        self.tool_group.addButton(self.btn_rect)
        self.tool_group.addButton(self.btn_poly)
        self.tool_group.addButton(self.btn_select)

        self.btn_rect.clicked.connect(lambda: self.tool_selected.emit("rect"))
        self.btn_poly.clicked.connect(lambda: self.tool_selected.emit("polygon"))
        self.btn_select.clicked.connect(lambda: self.tool_selected.emit("select"))

        sl.addWidget(self.btn_rect)
        sl.addWidget(self.btn_poly)
        sl.addWidget(self.btn_select)

        self.lbl_poly_hint = QLabel(
            tr("Poligono: clicca i vertici sul PDF, doppio clic o Invio per chiudere (tasto destro rimuove l'ultimo punto).")
        )
        self.lbl_poly_hint.setWordWrap(True)
        self.lbl_poly_hint.setStyleSheet("color: #888; font-size: 11px;")
        sl.addWidget(self.lbl_poly_hint)
        layout.addWidget(grp_shape)

        # 2. Color & Live Pick Color
        grp_color = QGroupBox(tr("Colore copertura"))
        cl = QVBoxLayout(grp_color)

        self.lbl_swatch = QLabel("#FFFFFF")
        self.lbl_swatch.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_swatch.setFixedHeight(32)
        cl.addWidget(self.lbl_swatch)

        self.btn_pick = QPushButton(tr("Pick Color (passa sul PDF)"))
        self.btn_pick.setCheckable(True)
        self.btn_pick.setToolTip(
            tr("Muovi il mouse sul PDF per leggere il colore in tempo reale e clicca per selezionarlo")
        )
        self.tool_group.addButton(self.btn_pick)
        self.btn_pick.clicked.connect(lambda: self.tool_selected.emit("eyedropper"))
        cl.addWidget(self.btn_pick)

        self.btn_choose_color = QPushButton(tr("Scegli colore manualmente..."))
        self.btn_choose_color.clicked.connect(self.color_dialog_requested.emit)
        cl.addWidget(self.btn_choose_color)

        self.chk_outlines = QCheckBox(tr("Mostra bordi delle bozze"))
        self.chk_outlines.setChecked(True)
        self.chk_outlines.toggled.connect(self.outlines_toggled.emit)
        cl.addWidget(self.chk_outlines)
        layout.addWidget(grp_color)

        # 3. Mode (Overlay vs Rasterize)
        grp_mode = QGroupBox(tr("Modalità di applicazione"))
        ml = QVBoxLayout(grp_mode)
        self.rb_overlay = QRadioButton(tr("Layer sopra (vettoriale)"))
        self.rb_overlay.setChecked(True)
        self.rb_raster = QRadioButton(tr("Rasterizza pagina (massima sicurezza)"))
        ml.addWidget(self.rb_overlay)
        ml.addWidget(self.rb_raster)

        row_dpi = QHBoxLayout()
        row_dpi.addWidget(QLabel(tr("Risoluzione:")))
        self.combo_dpi = QComboBox()
        self.combo_dpi.addItem("150 DPI", 150)
        self.combo_dpi.addItem("200 DPI", 200)
        self.combo_dpi.addItem("300 DPI", 300)
        self.combo_dpi.setCurrentIndex(1)
        self.combo_dpi.setEnabled(False)
        row_dpi.addWidget(self.combo_dpi)
        ml.addLayout(row_dpi)

        self.rb_raster.toggled.connect(self.combo_dpi.setEnabled)
        layout.addWidget(grp_mode)

        # 4. Apply & Draft actions
        self.lbl_drafts = QLabel(tr("Nessun whiteout disegnato su questa pagina"))
        self.lbl_drafts.setWordWrap(True)
        self.lbl_drafts.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.lbl_drafts)

        self.btn_apply = QPushButton(tr("Applica whiteout"))
        self.btn_apply.setMinimumHeight(36)
        self.btn_apply.setStyleSheet(
            "QPushButton { background-color: #1976d2; color: white; font-weight: bold; border-radius: 5px; }"
            "QPushButton:hover { background-color: #1e88e5; }"
            "QPushButton:disabled { background-color: #555; color: #aaa; }"
        )
        self.btn_apply.clicked.connect(self._emit_apply)
        layout.addWidget(self.btn_apply)

        row_draft_btns = QHBoxLayout()
        self.btn_del_sel = QPushButton(tr("Elimina sel."))
        self.btn_del_sel.clicked.connect(self.delete_selected_requested.emit)
        self.btn_clear = QPushButton(tr("Annulla bozze"))
        self.btn_clear.clicked.connect(self.clear_drafts_requested.emit)
        row_draft_btns.addWidget(self.btn_del_sel)
        row_draft_btns.addWidget(self.btn_clear)
        layout.addLayout(row_draft_btns)

        layout.addStretch()
        self.set_color_display((255, 255, 255))

    def _emit_apply(self) -> None:
        mode: ApplyMode = "rasterize" if self.rb_raster.isChecked() else "overlay"
        dpi = int(self.combo_dpi.currentData())
        self.apply_requested.emit(mode, dpi)

    def set_color_display(self, rgb: tuple[int, int, int], preview: bool = False) -> None:
        r, g, b = rgb
        hex_code = f"#{r:02X}{g:02X}{b:02X}"
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        fg = "#111111" if luma > 140 else "#FFFFFF"
        suffix = tr(" (anteprima)") if preview else ""
        self.lbl_swatch.setText(f"{hex_code}{suffix}")
        self.lbl_swatch.setStyleSheet(
            f"QLabel {{ background-color: {hex_code}; color: {fg}; "
            f"border: 1px solid #888; border-radius: 4px; font-weight: bold; }}"
        )

    def set_active_tool_button(self, tool: ToolMode) -> None:
        if tool == "rect":
            self.btn_rect.setChecked(True)
        elif tool == "polygon":
            self.btn_poly.setChecked(True)
        elif tool == "eyedropper":
            self.btn_pick.setChecked(True)
        else:
            self.btn_select.setChecked(True)

    def update_draft_state(self, count: int, has_selected: bool, has_open_poly: bool) -> None:
        if count == 0 and not has_open_poly:
            self.lbl_drafts.setText(tr("Disegna sulla pagina, poi clicca Applica."))
        elif count == 1:
            self.lbl_drafts.setText(tr("1 whiteout pronto da applicare."))
        else:
            self.lbl_drafts.setText(tr("{count} whiteout pronti da applicare.").format(count=count))
        self.btn_apply.setEnabled(count > 0 or has_open_poly)
        self.btn_del_sel.setEnabled(has_selected)
        self.btn_clear.setEnabled(count > 0)


class CropPanel(QWidget):
    """Right-hand panel for interactive PDF page cropping (image-editor style)."""

    apply_requested = pyqtSignal(str, str)  # scope ("current"|"all"|"range"), range_text
    reset_requested = pyqtSignal()
    close_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(250)
        self.setMaximumWidth(300)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        hint = QLabel(
            tr("Trascina le maniglie del riquadro sulla pagina (o disegna un nuovo riquadro) "
            "per scegliere l'area da mantenere.")
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #9aa0aa; font-size: 11px;")
        layout.addWidget(hint)

        self.lbl_size = QLabel(tr("Area ritaglio: —"))
        self.lbl_size.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.lbl_size)

        grp = QGroupBox(tr("Applica ritaglio a"))
        gl = QVBoxLayout(grp)
        self.rb_cur = QRadioButton(tr("Solo pagina corrente"))
        self.rb_all = QRadioButton(tr("Tutte le pagine"))
        self.rb_range = QRadioButton(tr("Intervallo (es. 1, 3-5):"))
        self.edit_range = QLineEdit()
        self.edit_range.setPlaceholderText("1, 3-5")
        self.edit_range.setEnabled(False)
        self.rb_range.toggled.connect(self.edit_range.setEnabled)
        self.rb_cur.setChecked(True)
        gl.addWidget(self.rb_cur)
        gl.addWidget(self.rb_all)
        gl.addWidget(self.rb_range)
        gl.addWidget(self.edit_range)
        layout.addWidget(grp)

        self.btn_apply = QPushButton(tr("Applica ritaglio"))
        self.btn_apply.setMinimumHeight(36)
        self.btn_apply.setStyleSheet(
            "QPushButton { background-color: #1976d2; color: white; font-weight: bold; border-radius: 5px; }"
            "QPushButton:hover { background-color: #1e88e5; }"
        )
        self.btn_apply.clicked.connect(self._emit_apply)
        layout.addWidget(self.btn_apply)

        row_sec = QHBoxLayout()
        btn_reset = QPushButton(tr("Reimposta"))
        btn_reset.clicked.connect(self.reset_requested.emit)
        btn_close = QPushButton(tr("Chiudi"))
        btn_close.clicked.connect(self.close_requested.emit)
        row_sec.addWidget(btn_reset)
        row_sec.addWidget(btn_close)
        layout.addLayout(row_sec)
        layout.addStretch()

    def _emit_apply(self) -> None:
        if self.rb_all.isChecked():
            scope = "all"
        elif self.rb_range.isChecked():
            scope = "range"
        else:
            scope = "current"
        self.apply_requested.emit(scope, self.edit_range.text())

    def set_size_label(self, w_pt: float, h_pt: float) -> None:
        self.lbl_size.setText(tr("Area ritaglio: {size}").format(size=_pt_to_mm_str(w_pt, h_pt)))


class SearchPanel(QWidget):
    """Right-hand search panel showing cropped visual previews of every occurrence."""

    search_requested = pyqtSignal(str)
    match_selected = pyqtSignal(int)  # index in current matches list
    clear_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(265)
        self.setMaximumWidth(330)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        row_in = QHBoxLayout()
        row_in.setSpacing(4)
        self.edit_query = QLineEdit()
        self.edit_query.setPlaceholderText(tr("Cerca testo nel PDF..."))
        self.edit_query.returnPressed.connect(self._emit_search)
        self.btn_find = QPushButton(tr("Trova"))
        self.btn_find.clicked.connect(self._emit_search)
        self.btn_clear = QPushButton("×")
        self.btn_clear.setMaximumWidth(28)
        self.btn_clear.setToolTip(tr("Pulisci ricerca"))
        self.btn_clear.clicked.connect(self._clear)
        row_in.addWidget(self.edit_query, 1)
        row_in.addWidget(self.btn_find)
        row_in.addWidget(self.btn_clear)
        layout.addLayout(row_in)

        self.lbl_count = QLabel(tr("Inserisci una parola e premi Invio."))
        self.lbl_count.setStyleSheet("color: #9aa0aa; font-size: 11px;")
        layout.addWidget(self.lbl_count)

        self.results_list = QListWidget()
        self.results_list.setSpacing(6)
        self.results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.results_list.setStyleSheet(
            "QListWidget { background-color: #25272b; border: 1px solid #3c4048; border-radius: 4px; }"
            "QListWidget::item { background-color: #32353b; border: 1px solid #454952; border-radius: 4px; padding: 4px; }"
            "QListWidget::item:selected { background-color: #2c4a6e; border: 1px solid #3399ff; }"
        )
        self.results_list.currentRowChanged.connect(
            lambda row: self.match_selected.emit(row) if row >= 0 else None
        )
        layout.addWidget(self.results_list, 1)

    def focus_input(self) -> None:
        self.edit_query.setFocus()
        self.edit_query.selectAll()

    def _emit_search(self) -> None:
        self.search_requested.emit(self.edit_query.text())

    def _clear(self) -> None:
        self.edit_query.clear()
        self.results_list.clear()
        self.lbl_count.setText(tr("Inserisci una parola e premi Invio."))
        self.clear_requested.emit()

    def set_results(self, model: PDFDocumentModel, matches: list[SearchMatch]) -> None:
        self.results_list.clear()
        n = len(matches)
        if n == 0:
            self.lbl_count.setText(tr("Nessuna ricorrenza trovata."))
            return
        self.lbl_count.setText(tr("1 ricorrenza trovata") if n == 1 else tr("{n} ricorrenze trovate").format(n=n))

        # Room left for a preview inside spacing, borders and margins of a card
        preview_w = max(170, min(300, self.results_list.viewport().width() - 38))
        for idx, m in enumerate(matches):
            card = QWidget()
            cl = QVBoxLayout(card)
            cl.setContentsMargins(4, 4, 4, 4)
            cl.setSpacing(3)

            hdr = ElidedLabel(tr("Pag. {page}  —  {snippet}").format(page=m.page_index + 1, snippet=m.snippet))
            hdr.setStyleSheet("color: #e6e9ef; font-size: 11px;")
            cl.addWidget(hdr)

            try:
                raw, w, h, stride = model.render_match_preview_rgb(m, width_px=preview_w, height_px=60)
                img = QImage(raw, w, h, stride, QImage.Format.Format_RGB888).copy()
                lbl_img = QLabel()
                lbl_img.setPixmap(QPixmap.fromImage(img))
                lbl_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lbl_img.setStyleSheet("border: 1px solid #555; background: white;")
                cl.addWidget(lbl_img)
            except Exception:
                pass

            item = QListWidgetItem(self.results_list)
            item.setData(Qt.ItemDataRole.UserRole, idx)
            item.setSizeHint(QSize(0, card.sizeHint().height() + 10))
            self.results_list.addItem(item)
            self.results_list.setItemWidget(item, card)


class MainWindow(QMainWindow):
    """Kolumella application main window."""

    def __init__(self, initial_file: str | None = None) -> None:
        super().__init__()
        self.setWindowTitle("Kolumella")
        self.resize(1240, 800)
        self.setAcceptDrops(True)

        self.model = PDFDocumentModel()
        self._current_page: int = -1
        self._whiteout_color: tuple[int, int, int] = (255, 255, 255)
        self._last_draw_tool: ToolMode = "rect"
        self._export_mode: ExportMode = "overlay"
        self._raster_dpi: int = 200
        self._syncing_lists = False
        self._search_matches: list[SearchMatch] = []
        self._active_match_index: int = -1
        self._thumbs_visible_before_grid: bool = True
        self._thumbs_visible_before_edit: bool = True
        self._accepted_losses: set[str] = set()  # warnings already accepted for this document

        # Thumbnails are drawn only when they are visible
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(0)
        self._thumb_timer.timeout.connect(self._render_visible_thumbnails)

        self._fit_pending = False  # fit the page once the window has its real size

        self._build_ui()
        self._restore_layout()
        self._update_actions_state()

        if initial_file:
            p = Path(initial_file)
            if p.exists():
                if p.suffix.lower() == ".pdf":
                    self._load_pdf(p)
                elif p.suffix.lower() in ALL_SUPPORTED_EXTS:
                    self._insert_paths([p], insert_at=0, fit_a4=False)

    # --- UI Setup ---

    def _build_ui(self) -> None:
        # Remove bottom horizontal status bar completely
        self.setStatusBar(None)

        # Central area: Stack of [0] Single-page canvas, [1] Large draggable Grid view
        self.right_stack = QStackedWidget(self)
        self.setCentralWidget(self.right_stack)

        self.canvas = PageCanvas()
        self.canvas.set_document(self.model)
        self.canvas.whiteout_added.connect(self._on_whiteout_added)
        self.canvas.whiteout_selected.connect(self._on_whiteout_selected)
        self.canvas.whiteout_moved.connect(self._on_whiteout_moved)
        self.canvas.whiteout_delete_requested.connect(self._on_whiteout_delete)
        self.canvas.color_picked.connect(self._on_color_picked)
        self.canvas.hover_color_changed.connect(self._on_hover_color_changed)
        self.canvas.crop_rect_changed.connect(self._on_crop_rect_changed)
        self.canvas.crop_apply_requested.connect(self._apply_crop_from_panel)
        self.canvas.zoom_requested.connect(self._on_zoom_factor)
        self.canvas.page_step_requested.connect(self._step_page)

        self.scroll_area = PageScrollArea(self.canvas)
        self.scroll_area.page_step_requested.connect(self._step_page)
        self.right_stack.addWidget(self.scroll_area)

        self.page_grid = PageGridWidget()
        self.page_grid.currentRowChanged.connect(self._on_page_selected)
        self.page_grid.itemSelectionChanged.connect(self._update_actions_state)
        self.page_grid.order_changed.connect(self._on_pages_reordered)
        self.page_grid.page_activated.connect(self._open_page_from_grid)
        self.page_grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.page_grid.customContextMenuRequested.connect(
            lambda pos: self._show_page_context_menu(self.page_grid, pos)
        )
        self.right_stack.addWidget(self.page_grid)

        self.start_page = StartPage()
        self.start_page.open_requested.connect(self._dialog_open_pdf)
        self.right_stack.addWidget(self.start_page)

        self.toast = Toast(self.right_stack)
        self.placement_bar = PlacementBar(self.right_stack)
        self.placement_bar.confirmed.connect(lambda: self._end_signature_placement(True))
        self.placement_bar.cancelled.connect(lambda: self._end_signature_placement(False))
        self._sign_dialog = None  # waiting while the signature box is placed on the page
        self.canvas.signature_box_changed.connect(self.placement_bar.set_ready)
        self.canvas.signature_cancelled.connect(lambda: self._end_signature_placement(False))
        self.right_stack.installEventFilter(self)
        self.canvas.text_committed.connect(self._on_text_committed)
        self.canvas.form_value_set.connect(self._on_form_value_set)
        self.canvas.text_delete_requested.connect(self._delete_text)
        self.canvas.text_tool_closed.connect(lambda: self.act_text.setChecked(False))
        self.canvas.link_activated.connect(self._follow_link)
        self.canvas.text_copied.connect(lambda: self._notify(tr("Testo copiato negli appunti.")))

        # Left collapsible Thumbnails Dock (closable & toggleable, never locked!)
        self.sidebar = QWidget()
        side_layout = QVBoxLayout(self.sidebar)
        side_layout.setContentsMargins(6, 6, 6, 6)
        side_layout.setSpacing(6)

        self.lbl_pages = QLabel(tr("Pagine (0)"))
        self.lbl_pages.setStyleSheet("font-weight: bold;")
        side_layout.addWidget(self.lbl_pages)

        self.thumb_list = ThumbnailListWidget()
        self.thumb_list.currentRowChanged.connect(self._on_page_selected)
        self.thumb_list.order_changed.connect(self._on_pages_reordered)
        self.thumb_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.thumb_list.customContextMenuRequested.connect(
            lambda pos: self._show_page_context_menu(self.thumb_list, pos)
        )
        side_layout.addWidget(self.thumb_list, 1)
        for lw in (self.thumb_list, self.page_grid):
            lw.verticalScrollBar().valueChanged.connect(self._schedule_thumbnails)
            lw.horizontalScrollBar().valueChanged.connect(self._schedule_thumbnails)
            lw.viewport().installEventFilter(self)

        page_btns = QHBoxLayout()
        page_btns.setSpacing(4)
        self.btn_up = QPushButton("↑")
        self.btn_up.setToolTip(tr("Sposta pagina su"))
        self.btn_up.clicked.connect(lambda: self._move_current_page(-1))
        self.btn_down = QPushButton("↓")
        self.btn_down.setToolTip(tr("Sposta pagina giù"))
        self.btn_down.clicked.connect(lambda: self._move_current_page(1))
        self.btn_del_page = QPushButton(tr("Elimina"))
        self.btn_del_page.setToolTip(tr("Rimuovi pagina corrente"))
        self.btn_del_page.clicked.connect(self._remove_current_page)
        page_btns.addWidget(self.btn_up)
        page_btns.addWidget(self.btn_down)
        page_btns.addWidget(self.btn_del_page)
        side_layout.addLayout(page_btns)

        self.thumb_dock = QDockWidget(tr("Miniature"), self)
        self.thumb_dock.setObjectName("thumbDock")
        self.thumb_dock.setWidget(self.sidebar)
        self.thumb_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.thumb_dock)
        self.thumb_dock.visibilityChanged.connect(self._on_thumb_dock_visibility)

        # Right Whiteout Dock Panel (hidden until user clicks Whiteout)
        self.whiteout_panel = WhiteoutPanel()
        self.whiteout_panel.tool_selected.connect(self._set_tool)
        self.whiteout_panel.color_dialog_requested.connect(self._choose_color_dialog)
        self.whiteout_panel.outlines_toggled.connect(self.canvas.set_show_outlines)
        self.whiteout_panel.apply_requested.connect(self._apply_whiteouts)
        self.whiteout_panel.delete_selected_requested.connect(self._delete_selected_whiteout)
        self.whiteout_panel.clear_drafts_requested.connect(self._clear_current_whiteouts)

        self.whiteout_dock = QDockWidget("Whiteout", self)
        self.whiteout_dock.setObjectName("whiteoutDock")
        self.whiteout_dock.setWidget(self.whiteout_panel)
        self.whiteout_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.whiteout_dock)
        self.whiteout_dock.hide()
        self.whiteout_dock.visibilityChanged.connect(self._on_whiteout_dock_visibility)

        # Right Search Dock Panel (hidden until user clicks Cerca / Ctrl+F)
        self.search_panel = SearchPanel()
        self.search_panel.search_requested.connect(self._run_search)
        self.search_panel.match_selected.connect(self._jump_to_match)
        self.search_panel.clear_requested.connect(self._clear_search)

        self.search_dock = QDockWidget(tr("Cerca"), self)
        self.search_dock.setObjectName("searchDock")
        self.search_dock.setWidget(self.search_panel)
        self.search_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.search_dock)
        self.search_dock.hide()
        self.search_dock.visibilityChanged.connect(self._on_search_dock_visibility)

        # Right Crop Dock Panel (hidden until user activates Ritaglia / C)
        self.crop_panel = CropPanel()
        self.crop_panel.apply_requested.connect(self._apply_crop)
        self.crop_panel.reset_requested.connect(self.canvas.reset_crop_rect)
        self.crop_panel.close_requested.connect(lambda: self.crop_dock.hide())

        self.crop_dock = QDockWidget(tr("Ritaglia"), self)
        self.crop_dock.setObjectName("cropDock")
        self.crop_dock.setWidget(self.crop_panel)
        self.crop_dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.crop_dock)
        self.crop_dock.hide()
        self.crop_dock.visibilityChanged.connect(self._on_crop_dock_visibility)

        # Bookmarks panel (hidden until the user opens it)
        self.outline_tree = QTreeWidget()
        self.outline_tree.setHeaderHidden(True)
        self.outline_tree.itemClicked.connect(self._on_outline_clicked)
        self.outline_tree.itemActivated.connect(self._on_outline_clicked)
        self.outline_dock = QDockWidget(tr("Segnalibri"), self)
        self.outline_dock.setObjectName("outlineDock")
        self.outline_dock.setWidget(self.outline_tree)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.outline_dock)
        self.outline_dock.hide()

        self._create_actions()
        self._build_single_bar()

    def _new_action(self, text: str) -> QAction:
        """An action that first writes the open text box to the document."""
        act = QAction(text, self)
        act.triggered.connect(lambda *_: self.canvas.commit_text_box())
        self._all_actions.append(act)
        return act

    def _create_actions(self) -> None:
        self._all_actions: list[QAction] = []
        self.act_open = self._new_action(tr("Apri"))
        self.act_open.setShortcut(QKeySequence.StandardKey.Open)
        self.act_open.triggered.connect(self._dialog_open_pdf)

        self.act_save = self._new_action(tr("Salva"))
        self.act_save.setShortcut(QKeySequence.StandardKey.Save)
        self.act_save.triggered.connect(self._save_pdf)

        self.act_save_as = self._new_action(tr("Salva con nome..."))
        self.act_save_as.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.act_save_as.triggered.connect(self._save_pdf_as)

        self.act_compress = self._new_action(tr("Riduci peso..."))
        self.act_compress.setToolTip(tr("Comprimi il PDF per ridurre la dimensione del file"))
        self.act_compress.triggered.connect(self._dialog_compress)

        self.act_sign = self._new_action(tr("Firma..."))
        self.act_sign.setToolTip(tr("Firma digitale PAdES, CAdES o ASiC-S con smart card o token, o invia ad Aruba Sign"))
        self.act_sign.triggered.connect(self._dialog_sign)

        self.act_save_locked = self._new_action(tr("Salva copia protetta..."))
        self.act_save_locked.triggered.connect(self._dialog_save_locked)

        self.act_print = self._new_action(tr("Stampa..."))
        self.act_print.setShortcut(QKeySequence.StandardKey.Print)
        self.act_print.triggered.connect(self._dialog_print)

        self.act_extract = self._new_action(tr("Estrai o dividi pagine..."))
        self.act_extract.triggered.connect(self._dialog_extract)

        self.act_images = self._new_action(tr("Esporta come immagini..."))
        self.act_images.triggered.connect(self._dialog_images)

        self.act_metadata = self._new_action(tr("Rimuovi metadati..."))
        self.act_metadata.triggered.connect(self._dialog_metadata)

        self.act_text = self._new_action(tr("Riquadro di testo"))
        self.act_text.setCheckable(True)
        self.act_text.setShortcut(QKeySequence("T"))
        self.act_text.setToolTip(
            tr("Riquadro di testo: disegnalo sulla pagina e scrivi (T)")
        )
        self.act_text.toggled.connect(self._toggle_text_tool)

        self.act_image = self._new_action(tr("Immagine sulla pagina..."))
        self.act_image.setShortcut(QKeySequence("I"))
        self.act_image.setToolTip(tr("Metti un'immagine sulla pagina, per esempio una firma o un logo (I)"))
        self.act_image.triggered.connect(self._place_image)

        self.act_numbers = self._new_action(tr("Numeri di pagina..."))
        self.act_numbers.triggered.connect(self._dialog_numbers)

        self.act_stamp = self._new_action(tr("Timbro..."))
        self.act_stamp.triggered.connect(self._dialog_stamp)

        self.act_outline = self.outline_dock.toggleViewAction()
        self.act_outline.setText(tr("Segnalibri"))
        self.outline_dock.visibilityChanged.connect(self._refresh_outline)

        self.act_settings = self._new_action(tr("Impostazioni..."))
        self.act_settings.setShortcut(QKeySequence("Ctrl+,"))
        self.act_settings.setToolTip(tr("Immagini per la firma e server di marca temporale"))
        self.act_settings.triggered.connect(self._show_settings)

        self.act_about = self._new_action(tr("Informazioni su Kolumella"))
        self.act_about.triggered.connect(self._show_about)

        self.act_quit = self._new_action(tr("Esci"))
        self.act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        self.act_quit.triggered.connect(self.close)

        self.act_undo = self._new_action(tr("Annulla", "undo"))
        self.act_undo.setShortcut(QKeySequence.StandardKey.Undo)
        self.act_undo.triggered.connect(self._undo)

        self.act_redo = self._new_action(tr("Ripristina"))
        self.act_redo.setShortcut(QKeySequence.StandardKey.Redo)
        self.act_redo.triggered.connect(self._redo)

        self.act_copy_text = self._new_action(tr("Copia testo"))
        self.act_copy_text.setShortcut(QKeySequence.StandardKey.Copy)
        self.act_copy_text.triggered.connect(self.canvas.copy_selected_text)

        self.act_search = self._new_action(tr("Cerca"))
        self.act_search.setCheckable(True)
        self.act_search.setShortcut(QKeySequence.StandardKey.Find)
        self.act_search.setToolTip(tr("Cerca testo nel PDF (Ctrl+F)"))
        self.act_search.toggled.connect(self._toggle_search_panel)

        self.act_whiteout = self._new_action("Whiteout")
        self.act_whiteout.setCheckable(True)
        self.act_whiteout.setShortcut(QKeySequence("W"))
        self.act_whiteout.setToolTip(tr("Apri/chiudi il pannello Whiteout (W)"))
        self.act_whiteout.toggled.connect(self._toggle_whiteout_panel)

        self.act_crop = self._new_action(tr("Ritaglia"))
        self.act_crop.setCheckable(True)
        self.act_crop.setShortcut(QKeySequence("C"))
        self.act_crop.setToolTip(tr("Ritaglia una o più pagine PDF (C)"))
        self.act_crop.toggled.connect(self._toggle_crop_panel)

        self.act_insert = self._new_action(tr("Inserisci..."))
        self.act_insert.setShortcut(QKeySequence("Ctrl+I"))
        self.act_insert.setToolTip(
            tr("Inserisci PDF, immagini, Word/ODT/TXT/HTML in un punto specifico del documento")
        )
        self.act_insert.triggered.connect(lambda: self._dialog_insert())

        self.act_normalize = self._new_action(tr("Normalizza"))
        self.act_normalize.setToolTip(
            tr("Ridimensiona una o più pagine adattandole alle dimensioni di altre pagine del PDF")
        )
        self.act_normalize.triggered.connect(self._dialog_normalize)

        self.act_rot_left = self._new_action("↺ -90°")
        self.act_rot_left.setToolTip(tr("Ruota pagina di 90° a sinistra"))
        self.act_rot_left.triggered.connect(lambda: self._rotate_current_page(-90))

        self.act_rot_right = self._new_action("↻ +90°")
        self.act_rot_right.setToolTip(tr("Ruota pagina di 90° a destra"))
        self.act_rot_right.triggered.connect(lambda: self._rotate_current_page(90))

        self.act_del_page = self._new_action(tr("Elimina"))
        self.act_del_page.setToolTip(tr("Elimina la pagina o le pagine selezionate"))
        self.act_del_page.triggered.connect(self._remove_current_page)

        self.act_grid_mode = self._new_action(tr("Griglia"))
        self.act_grid_mode.setCheckable(True)
        self.act_grid_mode.setShortcut(QKeySequence("Ctrl+G"))
        self.act_grid_mode.setToolTip(
            tr("Mostra tutte le pagine come miniature grandi spostabili con il mouse")
        )
        self.act_grid_mode.toggled.connect(self._toggle_grid_mode)

        self.act_vector_view = self._new_action(tr("Solo testo e vettoriale"))
        self.act_vector_view.setCheckable(True)
        self.act_vector_view.setShortcut(QKeySequence("V"))
        self.act_vector_view.setToolTip(
            tr("Nasconde le immagini e mostra il testo, anche quello invisibile dell'OCR (V)")
        )
        self.act_vector_view.toggled.connect(self.canvas.set_vector_only)

        self.act_toggle_thumbs = self._new_action(tr("Miniature"))
        self.act_toggle_thumbs.setCheckable(True)
        self.act_toggle_thumbs.setChecked(True)
        self.act_toggle_thumbs.setToolTip(tr("Mostra/nascondi la colonna laterale delle miniature"))
        self.act_toggle_thumbs.toggled.connect(self._toggle_thumb_dock)

        self.act_zoom_out = self._new_action("Zoom −")
        self.act_zoom_out.setShortcut(QKeySequence.StandardKey.ZoomOut)
        self.act_zoom_out.triggered.connect(lambda: self._on_zoom_factor(1 / 1.15))

        self.act_zoom_in = self._new_action("Zoom +")
        self.act_zoom_in.setShortcut(QKeySequence.StandardKey.ZoomIn)
        self.act_zoom_in.triggered.connect(lambda: self._on_zoom_factor(1.15))

        self.act_fit = self._new_action(tr("Adatta larghezza"))
        self.act_fit.setShortcut(QKeySequence("Ctrl+0"))
        self.act_fit.triggered.connect(self._fit_width)

        self._tool_icons = {
            self.act_save: "save",
            self.act_undo: "undo",
            self.act_redo: "redo",
            self.act_search: "search",
            self.act_whiteout: "whiteout",
            self.act_crop: "crop",
            self.act_text: "text",
            self.act_rot_left: "rotate_left",
            self.act_rot_right: "rotate_right",
        }
        self.act_save.setToolTip(tr("Salva (Ctrl+S)"))
        self.act_undo.setToolTip(tr("Annulla (Ctrl+Z)"))
        self.act_redo.setToolTip(tr("Ripristina (Ctrl+Shift+Z)"))
        self._apply_icons()

        # Register shortcuts on the main window so they work even inside dropdown menus
        for act in (
            self.act_open,
            self.act_save,
            self.act_save_as,
            self.act_quit,
            self.act_settings,
            self.act_print,
            self.act_text,
            self.act_image,
            self.act_undo,
            self.act_redo,
            self.act_copy_text,
            self.act_search,
            self.act_whiteout,
            self.act_crop,
            self.act_insert,
            self.act_grid_mode,
            self.act_vector_view,
            self.act_zoom_in,
            self.act_zoom_out,
            self.act_fit,
        ):
            self.addAction(act)

    def _apply_icons(self) -> None:
        color = self.palette().color(QPalette.ColorRole.WindowText)
        for act, name in self._tool_icons.items():
            act.setIcon(make_icon(name, color))

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and hasattr(self, "_tool_icons"):
            self._apply_icons()  # light/dark theme switched while running

    def _add_dropdown(self, tb: QToolBar, title: str, menu: QMenu) -> QToolButton:
        btn = QToolButton(tb)
        btn.setText(title)
        btn.setMenu(menu)
        btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        tb.addWidget(btn)
        return btn

    def _build_single_bar(self) -> None:
        """Build ONE unified single-row bar: dropdown menus + non-duplicated controls."""
        tb = QToolBar(tr("Barra principale"), self)
        tb.setObjectName("mainBar")
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        tb.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)

        m_file = QMenu("File", self)
        m_file.addAction(self.act_open)
        m_file.addAction(self.act_save)
        m_file.addAction(self.act_save_as)
        m_file.addAction(self.act_save_locked)
        m_file.addSeparator()
        m_file.addAction(self.act_print)
        m_file.addAction(self.act_extract)
        m_file.addAction(self.act_images)
        m_file.addAction(self.act_compress)
        m_file.addAction(self.act_metadata)
        m_file.addSeparator()
        m_file.addAction(self.act_sign)
        m_file.addSeparator()
        m_file.addAction(self.act_settings)
        m_file.addAction(self.act_about)
        m_file.addAction(self.act_quit)

        m_edit = QMenu(tr("Modifica"), self)
        m_edit.addAction(self.act_undo)
        m_edit.addAction(self.act_redo)
        m_edit.addSeparator()
        m_edit.addAction(self.act_copy_text)
        m_edit.addAction(self.act_search)
        m_edit.addSeparator()
        m_edit.addAction(self.act_text)
        m_edit.addAction(self.act_image)
        m_edit.addAction(self.act_whiteout)
        m_edit.addAction(self.act_crop)

        m_pages = QMenu(tr("Pagine"), self)
        m_pages.addAction(self.act_insert)
        m_pages.addAction(self.act_normalize)
        m_pages.addAction(self.act_numbers)
        m_pages.addAction(self.act_stamp)
        m_pages.addSeparator()
        m_pages.addAction(self.act_rot_left)
        m_pages.addAction(self.act_rot_right)
        m_pages.addAction(self.act_del_page)

        m_view = QMenu(tr("Visualizza"), self)
        m_view.addAction(self.act_grid_mode)
        m_view.addAction(self.act_vector_view)
        m_view.addAction(self.act_toggle_thumbs)
        m_view.addAction(self.act_outline)

        self._menu_buttons: dict[str, QToolButton] = {
            "File": self._add_dropdown(tb, "File", m_file),
            "Modifica": self._add_dropdown(tb, tr("Modifica"), m_edit),
            "Pagine": self._add_dropdown(tb, tr("Pagine"), m_pages),
            "Visualizza": self._add_dropdown(tb, tr("Visualizza"), m_view),
        }

        tb.addSeparator()

        # Most used tools, one click away
        tb.addAction(self.act_save)
        tb.addAction(self.act_undo)
        tb.addAction(self.act_redo)
        tb.addSeparator()
        tb.addAction(self.act_search)
        tb.addAction(self.act_text)
        tb.addAction(self.act_whiteout)
        tb.addAction(self.act_crop)
        tb.addAction(self.act_rot_left)
        tb.addAction(self.act_rot_right)
        tb.addSeparator()

        # Page counter + Zoom on the same single row
        tb.addWidget(QLabel(tr(" Pagina ")))
        self.spin_page_nav = QSpinBox()
        self.spin_page_nav.setMinimum(0)
        self.spin_page_nav.setMaximum(0)
        self.spin_page_nav.setFixedWidth(58)
        self.spin_page_nav.setToolTip(tr("Inserisci il numero di pagina e premi Invio per saltare"))
        self.spin_page_nav.editingFinished.connect(self._on_page_spin_jump)
        self.spin_page_nav.valueChanged.connect(self._on_page_spin_changed)
        tb.addWidget(self.spin_page_nav)

        self.lbl_total_pages = QLabel(tr(" di 0 "))
        tb.addWidget(self.lbl_total_pages)

        tb.addSeparator()

        btn_zo = QPushButton("−")
        btn_zo.setFixedWidth(26)
        btn_zo.setToolTip(tr("Riduci zoom (Ctrl+-)"))
        btn_zo.clicked.connect(lambda: self._on_zoom_factor(1 / 1.15))
        tb.addWidget(btn_zo)

        self.lbl_zoom = QLabel(" 125% ")
        tb.addWidget(self.lbl_zoom)

        btn_zi = QPushButton("+")
        btn_zi.setFixedWidth(26)
        btn_zi.setToolTip(tr("Aumenta zoom (Ctrl++)"))
        btn_zi.clicked.connect(lambda: self._on_zoom_factor(1.15))
        tb.addWidget(btn_zi)

        btn_fit = QPushButton(tr("Adatta"))
        btn_fit.setToolTip(tr("Adatta alla larghezza (Ctrl+0)"))
        btn_fit.clicked.connect(self._fit_width)
        tb.addWidget(btn_fit)

    def _notify(self, msg: str) -> None:
        # Bottom status bar intentionally removed per user preference: brief overlay instead
        self.toast.show_message(msg)

    # --- Start page & window layout ---

    def _sync_start_page(self) -> None:
        if not self.model.pages:
            self.right_stack.setCurrentWidget(self.start_page)
        elif self.right_stack.currentWidget() is self.start_page:
            self.right_stack.setCurrentIndex(1 if self.act_grid_mode.isChecked() else 0)

    def _restore_layout(self) -> None:
        adopt_old_settings()
        s = settings()
        # Documents and folders are deliberately not remembered: drop what an earlier
        # version may have saved
        if s.contains("recent") or s.contains("lastDir"):
            save_settings({"recent": None, "lastDir": None})
        geometry, state = s.value("geometry"), s.value("windowState")
        if geometry is not None:
            self.restoreGeometry(geometry)
        if state is not None:
            self.restoreState(state)
        # Search and editing panels always start closed
        for dock in (self.whiteout_dock, self.search_dock, self.crop_dock, self.outline_dock):
            dock.hide()
        self.act_toggle_thumbs.blockSignals(True)
        self.act_toggle_thumbs.setChecked(not self.thumb_dock.isHidden())
        self.act_toggle_thumbs.blockSignals(False)

    def _save_layout(self) -> None:
        # Leave the temporary modes first: they hide the thumbnails column
        for act in (self.act_grid_mode, self.act_whiteout, self.act_crop, self.act_search):
            act.setChecked(False)
        save_settings({"geometry": self.saveGeometry(), "windowState": self.saveState()})

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._fit_pending:
            QTimer.singleShot(0, self._fit_on_open)

    def _fit_on_open(self) -> None:
        """Fit the page to the window width, without magnifying beyond 150%."""
        self._fit_pending = False
        if not self.model.pages:
            return
        w_pt, _ = self.model.get_page_size(max(0, self._current_page))
        self.canvas.set_zoom(min(1.5, self._fit_width_zoom(w_pt)))
        self._update_zoom_label()

    # --- View & Panel Toggles ---

    def _toggle_thumb_dock(self, visible: bool) -> None:
        self.thumb_dock.setVisible(visible)

    def _on_thumb_dock_visibility(self, visible: bool) -> None:
        if self.act_toggle_thumbs.isChecked() != visible:
            self.act_toggle_thumbs.blockSignals(True)
            self.act_toggle_thumbs.setChecked(visible)
            self.act_toggle_thumbs.blockSignals(False)

    def _toggle_grid_mode(self, enabled: bool) -> None:
        if enabled:
            self.act_text.setChecked(False)
            self._thumbs_visible_before_grid = self.thumb_dock.isVisible()
            self.right_stack.setCurrentIndex(1)
            self.thumb_dock.hide()
            if self.whiteout_dock.isVisible():
                self.whiteout_dock.hide()
            if self.crop_dock.isVisible():
                self.crop_dock.hide()
        else:
            self.right_stack.setCurrentIndex(0)
            if self._thumbs_visible_before_grid:
                self.thumb_dock.show()

    def _open_page_from_grid(self, row: int) -> None:
        self._current_page = row
        self.act_grid_mode.setChecked(False)
        self._syncing_lists = True
        try:
            self.thumb_list.setCurrentRow(row)
        finally:
            self._syncing_lists = False
        self.canvas.set_page(row)
        self._sync_search_highlights()
        self._update_actions_state()

    def _toggle_whiteout_panel(self, checked: bool) -> None:
        if checked:
            self.act_text.setChecked(False)
            if self.act_grid_mode.isChecked():
                self.act_grid_mode.setChecked(False)
            if not self.crop_dock.isVisible():
                self._thumbs_visible_before_edit = self.thumb_dock.isVisible()
            self.thumb_dock.hide()
            if self.crop_dock.isVisible():
                self.crop_dock.hide()
            self.whiteout_dock.show()
            self._set_tool(self._last_draw_tool)
        else:
            self.whiteout_dock.hide()
            self.canvas.set_tool("select")

    def _on_whiteout_dock_visibility(self, visible: bool) -> None:
        if self.act_whiteout.isChecked() != visible:
            self.act_whiteout.blockSignals(True)
            self.act_whiteout.setChecked(visible)
            self.act_whiteout.blockSignals(False)
        if not visible and not self.crop_dock.isVisible():
            self.canvas.set_tool("select")
            if self._thumbs_visible_before_edit and not self.act_grid_mode.isChecked():
                self.thumb_dock.show()

    def _toggle_crop_panel(self, checked: bool) -> None:
        if checked:
            if not self.model.pages:
                self.act_crop.setChecked(False)
                return
            self.act_text.setChecked(False)
            if self.act_grid_mode.isChecked():
                self.act_grid_mode.setChecked(False)
            if not self.whiteout_dock.isVisible():
                self._thumbs_visible_before_edit = self.thumb_dock.isVisible()
            self.thumb_dock.hide()
            if self.whiteout_dock.isVisible():
                self.whiteout_dock.hide()
            self.crop_dock.show()
            self.canvas.set_tool("crop")
        else:
            self.crop_dock.hide()
            self.canvas.set_tool("select")

    def _on_crop_dock_visibility(self, visible: bool) -> None:
        if self.act_crop.isChecked() != visible:
            self.act_crop.blockSignals(True)
            self.act_crop.setChecked(visible)
            self.act_crop.blockSignals(False)
        if not visible and not self.whiteout_dock.isVisible():
            self.canvas.set_tool("select")
            if self._thumbs_visible_before_edit and not self.act_grid_mode.isChecked():
                self.thumb_dock.show()

    def _on_crop_rect_changed(self, rect_norm: tuple) -> None:
        if 0 <= self._current_page < len(self.model.pages):
            w_pt, h_pt = self.model.get_page_size(self._current_page)
            x1, y1, x2, y2 = rect_norm
            self.crop_panel.set_size_label(abs(x2 - x1) * w_pt, abs(y2 - y1) * h_pt)

    def _apply_crop_from_panel(self) -> None:
        self.crop_panel._emit_apply()

    def _apply_crop(self, scope: str, range_text: str) -> None:
        if not self.model.pages or self._current_page < 0:
            return
        rect_norm = self.canvas.crop_rect_norm()
        if rect_norm is None:
            return
        total = len(self.model.pages)
        if scope == "all":
            indices = list(range(total))
        elif scope == "range":
            try:
                indices = _parse_page_ranges(range_text, total)
            except ValueError:
                QMessageBox.warning(
                    self, tr("Intervallo non valido"), tr("Inserisci un intervallo valido (es. 1, 3-5).")
                )
                return
        else:
            indices = [self._current_page]

        if not indices:
            return
        try:
            changed = run_task(
                self, tr("Ritaglio in corso…"), lambda: self.model.crop_pages(indices, rect_norm)
            )
        except Exception as e:
            QMessageBox.critical(self, tr("Errore ritaglio"), str(e))
            return
        if changed > 0:
            self.crop_dock.hide()
            self._refresh_thumbnails(select_index=self._current_page)
            self._notify(tr("Ritagliata 1 pagina.") if changed == 1 else tr("Ritagliate {changed} pagine.").format(changed=changed))

    def _toggle_search_panel(self, checked: bool) -> None:
        if checked:
            if self.act_grid_mode.isChecked():
                self.act_grid_mode.setChecked(False)
            self.search_dock.show()
            self.search_panel.focus_input()
        else:
            self.search_dock.hide()

    def _on_search_dock_visibility(self, visible: bool) -> None:
        if self.act_search.isChecked() != visible:
            self.act_search.blockSignals(True)
            self.act_search.setChecked(visible)
            self.act_search.blockSignals(False)

    # --- Search ---

    def _run_search(self, query: str) -> None:
        with busy():
            self._search_matches = self.model.search_text(query)
            self._active_match_index = 0 if self._search_matches else -1
            self.search_panel.set_results(self.model, self._search_matches)
        if self._search_matches:
            self.search_panel.results_list.setCurrentRow(0)
            self._jump_to_match(0)
        else:
            self.canvas.set_search_highlights([], -1)

    def _jump_to_match(self, match_idx: int) -> None:
        if not (0 <= match_idx < len(self._search_matches)):
            return
        self._active_match_index = match_idx
        m = self._search_matches[match_idx]
        if self.act_grid_mode.isChecked():
            self.act_grid_mode.setChecked(False)
        if self._current_page != m.page_index:
            self._jump_to_page(m.page_index)
        else:
            self._sync_search_highlights()

    def _clear_search(self) -> None:
        self._search_matches.clear()
        self._active_match_index = -1
        self.canvas.set_search_highlights([], -1)

    def _sync_search_highlights(self) -> None:
        if not self._search_matches or self._current_page < 0:
            self.canvas.set_search_highlights([], -1)
            return
        page_rects: list[tuple[float, float, float, float]] = []
        active_local = -1
        for global_idx, m in enumerate(self._search_matches):
            if m.page_index == self._current_page:
                if global_idx == self._active_match_index:
                    active_local = len(page_rects)
                page_rects.append(m.rect_norm)
        self.canvas.set_search_highlights(page_rects, active_local)

    # --- Page Counter Jump ---

    def _update_page_counter(self) -> None:
        total = len(self.model.pages)
        self.spin_page_nav.blockSignals(True)
        try:
            if total == 0:
                self.spin_page_nav.setRange(0, 0)
                self.spin_page_nav.setValue(0)
                self.spin_page_nav.setEnabled(False)
                self.lbl_total_pages.setText(tr(" di 0 "))
            else:
                self.spin_page_nav.setEnabled(True)
                self.spin_page_nav.setRange(1, total)
                self.spin_page_nav.setValue(max(1, self._current_page + 1))
                self.lbl_total_pages.setText(tr(" di {total} ").format(total=total))
        finally:
            self.spin_page_nav.blockSignals(False)

    def _on_page_spin_changed(self, value: int) -> None:
        if 1 <= value <= len(self.model.pages) and (value - 1) != self._current_page:
            self._jump_to_page(value - 1)

    def _on_page_spin_jump(self) -> None:
        val = self.spin_page_nav.value()
        if 1 <= val <= len(self.model.pages):
            self._jump_to_page(val - 1)

    def _jump_to_page(self, page_index: int) -> None:
        if not (0 <= page_index < len(self.model.pages)):
            return
        self._syncing_lists = True
        try:
            self._current_page = page_index
            self.thumb_list.setCurrentRow(page_index)
            self.page_grid.setCurrentRow(page_index)
        finally:
            self._syncing_lists = False
        self.canvas.set_page(page_index)
        self._sync_search_highlights()
        self._update_actions_state()

    def _step_page(self, delta: int) -> None:
        if not self.model.pages or self.right_stack.currentIndex() != 0:
            return
        target = self._current_page + delta
        if 0 <= target < len(self.model.pages):
            self._jump_to_page(target)
            if delta > 0:
                QTimer.singleShot(0, self.scroll_area.scroll_to_top)
            elif delta < 0:
                QTimer.singleShot(0, self.scroll_area.scroll_to_bottom)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self.right_stack.currentIndex() == 0:
            if event.key() == Qt.Key.Key_PageDown:
                self._step_page(1)
                event.accept()
                return
            if event.key() == Qt.Key.Key_PageUp:
                self._step_page(-1)
                event.accept()
                return
        super().keyPressEvent(event)

    # --- Helpers ---

    def _update_title(self) -> None:
        name = self.model.current_path.name if self.model.current_path else tr("Nuovo documento")
        star = " *" if self.model.dirty else ""
        self.setWindowTitle(f"{name}{star} — Kolumella")

    def _update_actions_state(self) -> None:
        has_pages = len(self.model.pages) > 0
        has_sel_page = 0 <= self._current_page < len(self.model.pages)
        self._sync_start_page()
        for act in (
            self.act_save_locked,
            self.act_print,
            self.act_extract,
            self.act_images,
            self.act_metadata,
            self.act_numbers,
            self.act_stamp,
            self.act_image,
        ):
            act.setEnabled(has_pages)
        for act in (self.act_search, self.act_whiteout, self.act_grid_mode, self.act_text):
            act.setEnabled(has_pages or act.isChecked())
        self.act_save.setEnabled(has_pages)
        self.act_save_as.setEnabled(has_pages)
        self.act_normalize.setEnabled(has_pages)
        self.act_crop.setEnabled(has_sel_page)
        self.act_compress.setEnabled(has_pages)
        self.act_sign.setEnabled(has_pages)
        self.act_rot_left.setEnabled(has_sel_page)
        self.act_rot_right.setEnabled(has_sel_page)
        self.act_del_page.setEnabled(has_sel_page)
        self.btn_del_page.setEnabled(has_sel_page)
        self.btn_up.setEnabled(has_sel_page and self._current_page > 0)
        self.btn_down.setEnabled(has_sel_page and self._current_page < len(self.model.pages) - 1)
        self.act_undo.setEnabled(self.model.can_undo)
        self.act_redo.setEnabled(self.model.can_redo)

        draft_count = (
            len(self.model.pages[self._current_page].whiteouts) if has_sel_page else 0
        )
        self.whiteout_panel.update_draft_state(
            count=draft_count,
            has_selected=self.canvas.selected_id is not None,
            has_open_poly=self.canvas.has_in_progress_polygon(),
        )
        self._update_page_counter()
        self._update_title()
        if self._sign_dialog is not None:
            # Only moving around is allowed while the signature box is being placed
            allowed = (self.act_zoom_in, self.act_zoom_out, self.act_fit, self.act_toggle_thumbs)
            for act in self._all_actions:
                act.setEnabled(act in allowed)
            for btn in (self.btn_up, self.btn_down, self.btn_del_page):
                btn.setEnabled(False)

    def _make_thumb_icon(self, page_index: int, max_px: int = 160) -> QIcon:
        w_pt, h_pt = self.model.get_page_size(page_index)
        max_dim = max(w_pt, h_pt, 1.0)
        scale = max_px / max_dim
        raw, w, h, stride = self.model.render_page_rgb(
            page_index, scale=scale, include_whiteouts=True
        )
        img = QImage(raw, w, h, stride, QImage.Format.Format_RGB888).copy()
        return QIcon(QPixmap.fromImage(img))

    def _blank_thumb_icon(self, page_index: int, max_px: int) -> QIcon:
        w_pt, h_pt = self.model.get_page_size(page_index)
        scale = max_px / max(w_pt, h_pt, 1.0)
        pm = QPixmap(max(1, int(w_pt * scale)), max(1, int(h_pt * scale)))
        pm.fill(QColor(255, 255, 255))
        return QIcon(pm)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() in (QEvent.Type.Show, QEvent.Type.Resize):
            if obj is self.right_stack:
                self.toast.reposition()
                self.placement_bar.reposition()
            else:
                self._schedule_thumbnails()
        return super().eventFilter(obj, event)

    def _schedule_thumbnails(self, *_args) -> None:
        self._thumb_timer.start()

    def _render_visible_thumbnails(self) -> None:
        if task_running():  # the document is in use by the background task
            QTimer.singleShot(200, self._schedule_thumbnails)
            return
        for lw, max_px in ((self.thumb_list, 155), (self.page_grid, 240)):
            if not lw.isVisible():
                continue
            area = lw.viewport().rect()
            for i in range(min(lw.count(), len(self.model.pages))):
                it = lw.item(i)
                if it.data(THUMB_STALE_ROLE) and lw.visualItemRect(it).intersects(area):
                    it.setData(THUMB_STALE_ROLE, False)
                    it.setIcon(self._make_thumb_icon(i, max_px=max_px))

    def _page_label(self, i: int, with_size: bool = False) -> str:
        item = self.model.pages[i]
        wo_tag = f" • {len(item.whiteouts)}W" if item.whiteouts else ""
        if with_size:
            w_pt, h_pt = self.model.get_page_size(i)
            return tr("Pag. {page}{wo_tag}\n{size}").format(page=i + 1, wo_tag=wo_tag, size=_pt_to_mm_str(w_pt, h_pt))
        return tr("Pag. {page}{wo_tag}").format(page=i + 1, wo_tag=wo_tag)

    def _refresh_thumbnails(self, select_index: int | None = None) -> None:
        self._syncing_lists = True
        try:
            self.thumb_list.clear()
            self.page_grid.clear()
            for i, item in enumerate(self.model.pages):
                icon_small = self._blank_thumb_icon(i, max_px=155)
                icon_large = self._blank_thumb_icon(i, max_px=240)

                lw_s = QListWidgetItem(icon_small, self._page_label(i, with_size=False))
                lw_s.setData(Qt.ItemDataRole.UserRole, item.id)
                lw_s.setData(THUMB_STALE_ROLE, True)
                lw_s.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
                self.thumb_list.addItem(lw_s)

                lw_g = QListWidgetItem(icon_large, self._page_label(i, with_size=True))
                lw_g.setData(Qt.ItemDataRole.UserRole, item.id)
                lw_g.setData(THUMB_STALE_ROLE, True)
                lw_g.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
                self.page_grid.addItem(lw_g)

            self.lbl_pages.setText(tr("Pagine ({n})").format(n=len(self.model.pages)))

            if not self.model.pages:
                self._current_page = -1
                self.canvas.set_page(-1)
            else:
                target = self._current_page if select_index is None else select_index
                target = max(0, min(target, len(self.model.pages) - 1))
                self._current_page = target
                self.thumb_list.setCurrentRow(target)
                self.page_grid.setCurrentRow(target)
                self.canvas.set_page(target)
        finally:
            self._syncing_lists = False
        self._schedule_thumbnails()
        self._refresh_outline()
        self._update_actions_state()

    def _refresh_single_thumbnail(self, page_index: int) -> None:
        if 0 <= page_index < self.thumb_list.count():
            lw_s = self.thumb_list.item(page_index)
            lw_s.setText(self._page_label(page_index, with_size=False))
            lw_s.setData(THUMB_STALE_ROLE, True)
        if 0 <= page_index < self.page_grid.count():
            lw_g = self.page_grid.item(page_index)
            lw_g.setText(self._page_label(page_index, with_size=True))
            lw_g.setData(THUMB_STALE_ROLE, True)
        self._schedule_thumbnails()

    # --- File Actions ---

    def _confirm_losses(self, skip: frozenset[str] = frozenset()) -> bool:
        """Warn once per document when the written copy loses something."""
        losses = {}
        if self.model.has_signatures:
            losses["firma"] = tr("• le firme digitali già presenti verranno eliminate")
        if self.model.was_encrypted:
            losses["password"] = tr("• il file verrà scritto senza password né restrizioni")
        if self.model.has_tags:
            losses["tag"] = (
                tr("• le informazioni di accessibilità verranno eliminate: i programmi che leggono "
                "ad alta voce potrebbero funzionare peggio")
            )
        new = {
            k: v for k, v in losses.items() if k not in self._accepted_losses and k not in skip
        }
        if not new:
            return True
        answer = QMessageBox.warning(
            self,
            tr("Attenzione"),
            tr("Continuando, nel nuovo file:\n\n") + "\n".join(new.values()) + tr("\n\nVuoi continuare?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self._accepted_losses |= set(new)
        return True

    def _confirm_discard_if_dirty(self) -> bool:
        if not self.model.dirty:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(tr("Modifiche non salvate"))
        box.setText(tr("Il documento ha modifiche non salvate. Come vuoi procedere?"))

        btn_save = box.addButton(tr("Salva e chiudi"), QMessageBox.ButtonRole.AcceptRole)
        btn_continue = box.addButton(tr("Continua"), QMessageBox.ButtonRole.DestructiveRole)
        btn_cancel = box.addButton(tr("Annulla"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.setEscapeButton(btn_cancel)
        box.exec()

        clicked = box.clickedButton()
        if clicked is btn_save:
            return self._save_pdf()
        if clicked is btn_continue:
            return True
        return False

    def _load_pdf(self, path: Path) -> None:
        password = ""
        while True:
            try:
                with busy():
                    self.model.open_pdf(path, password=password)
                break
            except PasswordRequiredError:
                prompt = tr("{name} è protetto. Inserisci la password:").format(name=path.name)
                if password:
                    prompt = tr("Password errata.\n{prompt}").format(prompt=prompt)
                password, ok = QInputDialog.getText(
                    self, tr("Password PDF"), prompt, QLineEdit.EchoMode.Password
                )
                if not ok or not password:
                    return
            except Exception as e:
                QMessageBox.critical(self, tr("Errore apertura PDF"), str(e))
                return
        self._accepted_losses.clear()
        self._export_mode = "overlay"  # rasterizing is a choice for one document only
        self._clear_search()
        self.search_panel.results_list.clear()
        self._fit_pending = True
        self._refresh_thumbnails(select_index=0)
        if self.isVisible():
            self._fit_on_open()
        n = len(self.model.pages)
        self._notify(
            tr("Aperto {name} (1 pagina)").format(name=path.name) if n == 1 else tr("Aperto {name} ({n} pagine)").format(name=path.name, n=n)
        )

    def _dialog_open_pdf(self) -> None:
        if not self._confirm_discard_if_dirty():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Apri file PDF"), "", tr("File PDF (*.pdf);;Tutti i file (*)")
        )
        if path:
            self._load_pdf(Path(path))

    def _dialog_insert(self, preselected: list[Path] | None = None) -> None:
        dlg = InsertDialog(
            total_pages=len(self.model.pages),
            current_page=self._current_page,
            preselected_files=preselected,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        files = dlg.selected_files()
        if not files:
            return
        self._insert_paths(files, insert_at=dlg.insert_index(), fit_a4=dlg.fit_image_a4())

    def _insert_paths(self, paths: list[Path], insert_at: int, fit_a4: bool) -> None:
        was_empty = not self.model.pages
        count, errors = run_task(
            self,
            tr("Conversione e inserimento…"),
            lambda: self.model.insert_files(paths, insert_at=insert_at, fit_image_a4=fit_a4),
        )
        if errors:
            QMessageBox.warning(
                self,
                tr("Avviso inserimento"),
                tr("Alcuni file non sono stati convertiti:\n\n") + "\n".join(errors),
            )
        if count > 0:
            self._refresh_thumbnails(select_index=min(insert_at, len(self.model.pages) - 1))
            if was_empty:
                self._fit_pending = True
                if self.isVisible():
                    self._fit_on_open()
            self._notify(tr("Inserita 1 pagina.") if count == 1 else tr("Inserite {count} pagine.").format(count=count))

    def _dialog_normalize(self) -> None:
        if not self.model.pages:
            return
        cur = max(0, self._current_page)
        sel = self._selected_page_indices()
        dlg = NormalizePagesDialog(self.model, cur, selected_indices=sel, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            indices = dlg.target_indices(cur)
        except ValueError:
            QMessageBox.warning(self, tr("Intervallo non valido"), tr("Inserisci un intervallo valido (es. 1, 3-5)."))
            return
        if not indices:
            return
        tw, th = dlg.target_size()
        try:
            keep_aspect, auto_orient = dlg.chk_aspect.isChecked(), dlg.chk_orient.isChecked()
            changed = run_task(
                self,
                tr("Normalizzazione in corso…"),
                lambda: self.model.normalize_pages(
                    indices,
                    target_w=tw,
                    target_h=th,
                    keep_aspect=keep_aspect,
                    auto_orient=auto_orient,
                ),
            )
        except Exception as e:
            QMessageBox.critical(
                self,
                tr("Errore normalizzazione"),
                tr("Impossibile normalizzare le pagine:\n\n{e}").format(e=e),
            )
            return
        if changed > 0:
            self._refresh_thumbnails(select_index=self._current_page)
            self._notify(tr("Normalizzate {changed} pagine a {size}.").format(changed=changed, size=_pt_to_mm_str(tw, th)))

    def _dialog_compress(self) -> None:
        if not self.model.pages or not self._confirm_losses():
            return
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tmp_src = Path(tf.name)
        try:
            self._export_to(tmp_src, tr("Preparazione del PDF…"))
        except Exception as e:
            tmp_src.unlink(missing_ok=True)
            QMessageBox.critical(self, tr("Errore preparazione PDF"), str(e))
            return

        if self.model.current_path:
            cur = self.model.current_path
            suggested = str(cur.with_name(tr("{stem}_compresso.pdf").format(stem=cur.stem)))
        else:
            suggested = tr("documento.pdf")

        dlg = CompressDialog(tmp_src, suggested, self)
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.saved_path:
                self._notify(tr("PDF compresso salvato in {name}").format(name=dlg.saved_path.name))
        finally:
            dlg.cleanup()
            tmp_src.unlink(missing_ok=True)

    def _save_pdf(self) -> bool:
        if not self.model.pages:
            return False
        if self.model.current_path is None:
            return self._save_pdf_as()
        if self.model.unmodified_file_bytes() is not None:
            self._notify(tr("Nessuna modifica da salvare."))
            return True
        return self._do_export(self.model.current_path)

    def _save_pdf_as(self) -> bool:
        if not self.model.pages:
            return False
        dlg = ExportOptionsDialog(self._export_mode, self._raster_dpi, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        self._export_mode = dlg.selected_mode()
        self._raster_dpi = dlg.selected_dpi()

        suggested = str(self.model.current_path or tr("documento.pdf"))
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Salva PDF"), suggested, tr("File PDF (*.pdf)")
        )
        if not path:
            return False
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        return self._do_export(Path(path))

    def _do_export(self, path: Path) -> bool:
        if not self._confirm_losses():
            return False
        try:
            self._export_to(path, tr("Salvataggio in corso…"))
            self.model.mark_saved(path)
        except Exception as e:
            QMessageBox.critical(self, tr("Errore salvataggio PDF"), str(e))
            return False
        self._update_actions_state()
        self._notify(tr("Salvato {name}").format(name=path.name))
        return True

    def _export_to(self, path: Path, label: str, **options) -> None:
        """Write the document in the background with the current save options."""
        mode, dpi = self._export_mode, self._raster_dpi
        run_task(
            self,
            label,
            lambda: self.model.export_pdf(path, mode=mode, raster_dpi=dpi, **options),
        )

    def _suggested_name(self, suffix: str) -> str:
        cur = self.model.current_path
        return str(cur.with_name(f"{cur.stem}{suffix}")) if cur else tr("documento{suffix}").format(suffix=suffix)

    def _page_choice(self) -> PageChoice:
        return PageChoice(
            len(self.model.pages), self._selected_page_indices(), _parse_page_ranges
        )

    def _ask_folder(self, title: str) -> Path | None:
        cur = self.model.current_path
        folder = QFileDialog.getExistingDirectory(self, title, str(cur.parent) if cur else "")
        return Path(folder) if folder else None

    def _confirm_overwrite(self, paths: list[Path]) -> bool:
        existing = [p.name for p in paths if p.exists()]
        if not existing:
            return True
        shown = "\n".join(existing[:5]) + ("\n…" if len(existing) > 5 else "")
        answer = QMessageBox.question(
            self,
            tr("File già presenti"),
            tr("Nella cartella ci sono già {n} file con lo stesso nome:\n\n{shown}\n\n"
            "Vuoi sostituirli?").format(n=len(existing), shown=shown),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _is_current_file(self, path: Path) -> bool:
        cur = self.model.current_path
        return cur is not None and path.resolve() == cur.resolve()

    def _dialog_save_locked(self) -> None:
        dlg = PasswordDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, tr("Salva copia protetta"), self._suggested_name(tr("_protetto.pdf")), tr("File PDF (*.pdf)")
        )
        if not path:
            return
        dest = Path(path if path.lower().endswith(".pdf") else path + ".pdf")
        if self._is_current_file(dest):
            QMessageBox.warning(
                self,
                tr("Salva copia protetta"),
                tr("Scegli un nome diverso dal documento aperto: il salvataggio successivo "
                "lo riscriverebbe senza password."),
            )
            return
        if not self._confirm_losses(skip=frozenset({"password"})):
            return
        try:
            self._export_to(dest, tr("Salvataggio in corso…"), password=dlg.password())
        except Exception as e:
            QMessageBox.critical(self, tr("Errore salvataggio PDF"), str(e))
            return
        self._notify(tr("Copia protetta salvata: {name}").format(name=dest.name))

    def _dialog_extract(self) -> None:
        dlg = ExtractDialog(self._page_choice(), self)
        if dlg.exec() != QDialog.DialogCode.Accepted or not self._confirm_losses():
            return
        groups = dlg.groups()
        if len(groups) == 1:
            path, _ = QFileDialog.getSaveFileName(
                self, tr("Salva pagine estratte"), self._suggested_name(tr("_estratto.pdf")),
                tr("File PDF (*.pdf)"),
            )
            if not path:
                return
            targets = [Path(path if path.lower().endswith(".pdf") else path + ".pdf")]
        else:
            folder = self._ask_folder(tr("Cartella per i PDF divisi"))
            if folder is None:
                return
            stem = self.model.current_path.stem if self.model.current_path else tr("documento")
            digits = len(str(len(self.model.pages)))
            targets = []
            for g in groups:
                a, b = f"{g[0] + 1:0{digits}d}", f"{g[-1] + 1:0{digits}d}"
                pages = a if a == b else f"{a}-{b}"
                targets.append(folder / tr("{stem}_pag_{pages}.pdf").format(stem=stem, pages=pages))
            if not self._confirm_overwrite(targets):
                return
        if any(self._is_current_file(t) for t in targets):
            QMessageBox.warning(
                self, tr("Estrai pagine"), tr("Scegli un nome diverso dal documento aperto.")
            )
            return
        mode, dpi = self._export_mode, self._raster_dpi

        def work() -> None:
            for target, group in zip(targets, groups):
                self.model.export_pdf(target, mode=mode, raster_dpi=dpi, indices=group)

        try:
            run_task(self, tr("Estrazione in corso…"), work)
        except Exception as e:
            QMessageBox.critical(self, tr("Errore estrazione"), str(e))
            return
        self._notify(
            tr("Salvato {name}").format(name=targets[0].name) if len(targets) == 1 else tr("Creati {n} PDF.").format(n=len(targets))
        )

    def _dialog_images(self) -> None:
        dlg = ImagesDialog(self._page_choice(), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        folder = self._ask_folder(tr("Cartella per le immagini"))
        if folder is None:
            return
        stem = self.model.current_path.stem if self.model.current_path else tr("documento")
        ext, dpi = dlg.combo_format.currentData(), dlg.combo_dpi.currentData()
        digits = len(str(len(self.model.pages)))
        targets = {
            i: folder / tr("{stem}_pag_{page}{ext}").format(stem=stem, page=str(i + 1).zfill(digits), ext=ext) for i in dlg.choice.indices()
        }
        if not self._confirm_overwrite(list(targets.values())):
            return
        try:
            run_task(
                self, tr("Esportazione immagini…"), lambda: self.model.export_images(targets, dpi)
            )
        except Exception as e:
            QMessageBox.critical(self, tr("Errore esportazione immagini"), str(e))
            return
        n = len(targets)
        self._notify(tr("Creata 1 immagine.") if n == 1 else tr("Create {n} immagini.").format(n=n))

    def _show_settings(self) -> None:
        from settings_dialog import SettingsDialog

        before = saved_language()
        if SettingsDialog(self).exec() == QDialog.DialogCode.Accepted:
            self._notify(
                tr("Impostazioni salvate.")
                if saved_language() == before
                else tr("Impostazioni salvate. La lingua cambia al prossimo avvio.")
            )

    def _show_about(self) -> None:
        QMessageBox.information(
            self,
            tr("Informazioni su Kolumella"),
            tr("Kolumella {version} – editor PDF leggero\n"
            "Copyright (C) 2026 Enzo\n\n"
            "Software libero: puoi usarlo, modificarlo e ridistribuirlo secondo la licenza "
            "GNU GPL versione 3.\n"
            "È fornito SENZA ALCUNA GARANZIA, nei limiti consentiti dalla legge.\n\n"
            "Il testo della licenza è nel file LICENSE e su https://www.gnu.org/licenses/.").format(version=VERSION),
        )

    def _dialog_metadata(self) -> None:
        if self.model.strip_metadata:
            self._notify(tr("I metadati verranno già esclusi al salvataggio."))
            return
        dlg = MetadataDialog(self.model.metadata_entries(), self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.model.request_strip_metadata()
            self._update_actions_state()
            self._notify(tr("Salva il documento per completare la rimozione dei metadati."))

    def _dialog_print(self) -> None:
        if not self.model.pages:
            return
        # Loaded on demand: most sessions never print
        from PyQt6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter

        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(
            self.model.current_path.name if self.model.current_path else tr("documento.pdf")
        )
        total = len(self.model.pages)
        dlg = QPrintDialog(printer, self)
        dlg.setMinMax(1, total)
        dlg.setOption(QAbstractPrintDialog.PrintDialogOption.PrintCurrentPage, True)
        dlg.setOption(QAbstractPrintDialog.PrintDialogOption.PrintPageRange, True)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        kind = printer.printRange()
        if kind == QPrinter.PrintRange.CurrentPage:
            indices = [max(0, self._current_page)]
        elif kind == QPrinter.PrintRange.PageRange and printer.fromPage() > 0:
            indices = list(range(printer.fromPage() - 1, min(printer.toPage(), total)))
        else:
            indices = list(range(total))
        if printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
            indices.reverse()
        try:
            run_task(self, tr("Stampa in corso…"), lambda: self._print_pages(printer, indices))
        except Exception as e:
            QMessageBox.critical(self, tr("Errore di stampa"), str(e))
            return
        n = len(indices)
        self._notify(tr("Inviata 1 pagina alla stampante.") if n == 1 else tr("Inviate {n} pagine alla stampante.").format(n=n))

    def _print_pages(self, printer, indices: list[int]) -> None:
        """Draw the pages on `printer`: real size, reduced only when they do not fit."""
        from PyQt6.QtGui import QPageLayout
        from PyQt6.QtCore import QRectF

        painter = QPainter()
        try:
            for k, idx in enumerate(indices):
                w_pt, h_pt = self.model.get_page_size(idx)
                printer.setPageOrientation(
                    QPageLayout.Orientation.Landscape
                    if w_pt > h_pt
                    else QPageLayout.Orientation.Portrait
                )
                if k == 0:
                    if not painter.begin(printer):
                        raise RuntimeError(tr("La stampante non è disponibile."))
                elif not printer.newPage():
                    raise RuntimeError(tr("La stampante ha interrotto il lavoro."))
                area = printer.pageLayout().paintRectPixels(printer.resolution())
                dots = printer.resolution() / 72.0  # printer dots per point
                fit = min(1.0, area.width() / (w_pt * dots), area.height() / (h_pt * dots))
                w, h = w_pt * dots * fit, h_pt * dots * fit
                dpi = min(300.0, printer.resolution()) * fit
                raw, iw, ih, stride = self.model.render_page_rgb(
                    idx, scale=dpi / 72.0, include_whiteouts=True
                )
                img = QImage(raw, iw, ih, stride, QImage.Format.Format_RGB888)
                target = QRectF((area.width() - w) / 2.0, (area.height() - h) / 2.0, w, h)
                painter.drawImage(target, img)
        finally:
            if painter.isActive():
                painter.end()

    # --- Bookmarks & links ---

    def _refresh_outline(self, *_args) -> None:
        if self.outline_dock.isHidden():
            return
        self.outline_tree.clear()
        parents: list[QTreeWidgetItem] = []
        for level, title, page in self.model.outline_entries():
            node = QTreeWidgetItem([title])
            node.setToolTip(0, tr("Pagina {page}").format(page=page + 1))
            node.setData(0, Qt.ItemDataRole.UserRole, page)
            del parents[level:]
            if parents:
                parents[-1].addChild(node)
            else:
                self.outline_tree.addTopLevelItem(node)
            parents.append(node)
        if self.outline_tree.topLevelItemCount() == 0:
            node = QTreeWidgetItem([tr("Nessun segnalibro")])
            node.setFlags(Qt.ItemFlag.NoItemFlags)
            self.outline_tree.addTopLevelItem(node)
        self.outline_tree.expandToDepth(0)

    def _on_outline_clicked(self, node: QTreeWidgetItem, _column: int = 0) -> None:
        page = node.data(0, Qt.ItemDataRole.UserRole)
        if page is not None:
            self.act_grid_mode.setChecked(False)
            self._jump_to_page(page)

    def _follow_link(self, target) -> None:
        if isinstance(target, int):
            self._jump_to_page(target)
            return
        address = str(target)
        url = QUrl(address)
        if url.scheme().lower() not in ("http", "https", "mailto") or not url.isValid():
            QMessageBox.warning(
                self, tr("Link bloccato"), tr("Kolumella non apre questo tipo di link:\n\n{value}").format(value=address[:300])
            )
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("Apri link esterno"))
        box.setTextFormat(Qt.TextFormat.PlainText)
        # The encoded form shows look-alike characters in the site name for what they are
        shown = bytes(url.toEncoded()).decode("ascii", errors="replace")
        box.setText(tr("Il documento vuole aprire:\n\n{value}").format(value=shown[:500]))
        btn_open = box.addButton(tr("Apri"), QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton(tr("Annulla"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.setEscapeButton(btn_cancel)
        box.exec()
        if box.clickedButton() is btn_open:
            QDesktopServices.openUrl(url)

    # --- Added texts, page numbers & stamps ---

    def _toggle_text_tool(self, checked: bool) -> None:
        if checked:
            self.act_grid_mode.setChecked(False)
            self.act_whiteout.setChecked(False)
            self.act_crop.setChecked(False)
            self.canvas.set_tool("text")
        elif self.canvas._tool == "text":
            self.canvas.set_tool("select")

    def _on_text_committed(self, page_index: int, item, is_new: bool) -> None:
        if is_new:
            self.model.add_text(page_index, item)
        else:
            self.model.replace_text(page_index, item)
        self._refresh_single_thumbnail(page_index)
        self._update_actions_state()

    def _on_form_value_set(self, page_index: int, field, value) -> None:
        try:
            changed = self.model.set_form_value(page_index, field, value)
        except Exception as e:
            QMessageBox.critical(self, tr("Errore nel modulo"), str(e))
            return
        if changed:
            if page_index == self._current_page:
                self.canvas.rerender_page()
            self._refresh_single_thumbnail(page_index)
            self._update_actions_state()

    def _place_image(self) -> None:
        if self._current_page < 0:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("Scegli l'immagine"),
            "",
            tr("Immagini (") + " ".join(f"*{e}" for e in sorted(IMAGE_EXTS)) + ")",
        )
        if not path:
            return
        try:
            with busy():
                data, width, ratio = prepare_image(path)
        except Exception as e:
            QMessageBox.critical(self, tr("Immagine non leggibile"), str(e))
            return
        for act in (self.act_grid_mode, self.act_whiteout, self.act_crop, self.act_text):
            act.setChecked(False)
        self.canvas.place_image(data, width, ratio)

    def _delete_text(self, page_index: int, text_id: str) -> None:
        self.model.remove_text(page_index, text_id)
        self._refresh_single_thumbnail(page_index)
        self._update_actions_state()

    def _dialog_numbers(self) -> None:
        dlg = NumbersDialog(self._page_choice(), self.model.count_texts("number"), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        if dlg.remove_requested:
            self.model.remove_texts_of_kind("number")
            self._notify(tr("Numeri di pagina rimossi."))
        else:
            n = self.model.add_page_numbers(
                dlg.choice.indices(),
                dlg.combo_format.currentData(),
                dlg.combo_pos.currentData(),
                float(dlg.spin_size.value()),
                dlg.spin_first.value(),
            )
            self._notify(tr("Numerata 1 pagina.") if n == 1 else tr("Numerate {n} pagine.").format(n=n))
        self._refresh_thumbnails()

    def _dialog_stamp(self) -> None:
        dlg = StampDialog(self._page_choice(), self.model.count_texts("stamp"), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        if dlg.remove_requested:
            self.model.remove_texts_of_kind("stamp")
            self._notify(tr("Timbri rimossi."))
        else:
            n = self.model.add_stamp(
                dlg.choice.indices(),
                dlg.combo_text.currentText().strip(),
                dlg.btn_color.rgb,
                dlg.spin_opacity.value() / 100.0,
                dlg.combo_place.currentData(),
            )
            self._notify(tr("Timbrata 1 pagina.") if n == 1 else tr("Timbrate {n} pagine.").format(n=n))
        self._refresh_thumbnails()

    def _dialog_sign(self) -> None:
        if not self.model.pages:
            return
        # Loaded on demand: signing is optional and slows down startup
        try:
            from sign_dialog import SignDialog
        except ImportError as e:
            QMessageBox.information(
                self,
                tr("Firma digitale non installata"),
                tr("Per firmare installa il componente opzionale:\n\n"
                "uv pip install -r requirements-firma.txt\n\n({e})").format(e=e),
            )
            return

        with busy():  # it looks for card readers while opening
            dlg = SignDialog(
                total_pages=len(self.model.pages),
                current_page=self._current_page,
                parent=self,
            )
        self._run_sign_dialog(dlg)

    def _start_signature_placement(self, dlg) -> None:
        self._sign_dialog = dlg
        for act in (self.act_grid_mode, self.act_whiteout, self.act_crop, self.act_text):
            act.setChecked(False)
        spec = dlg.stamp_spec()
        from stamp import stamp_png

        self.canvas.start_signature(lambda w, h: stamp_png(w, h, spec))
        self.placement_bar.set_ready(False)
        self.placement_bar.show()
        self.placement_bar.raise_()
        self._update_actions_state()

    def _end_signature_placement(self, accept: bool) -> None:
        dlg = self._sign_dialog
        if dlg is None:
            return
        box = self.canvas.signature_rect() if accept else None
        self._sign_dialog = None
        self.placement_bar.hide()
        self.canvas.set_tool("select")
        # Actions that are always available, then the ones that depend on the document
        for act in self._all_actions:
            act.setEnabled(True)
        self._update_actions_state()
        if box is not None:
            dlg.set_custom_box(box)
        self._run_sign_dialog(dlg)

    def _run_sign_dialog(self, dlg) -> None:
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        if accepted and dlg.action_choice() == "place":
            self._start_signature_placement(dlg)
            return
        if accepted and not self._sign_with(dlg):
            self._run_sign_dialog(dlg)  # failed: back to the dialog, nothing to fill in again
            return
        dlg.forget_pins()
        dlg.deleteLater()

    def _sign_with(self, dlg) -> bool:
        """Sign as chosen in the dialog. False if it failed and can be tried again."""
        from signing import (
            explain_error,
            launch_arubasign,
            make_aruba_temp_path,
            sign_pdf_pkcs11,
        )

        choice = dlg.action_choice()
        if choice == "arubasign":
            target = self.model.current_path
            if target is None or self.model.dirty:
                if not self._confirm_losses():
                    return True
                stem = target.stem if target else tr("documento")
                try:
                    target = make_aruba_temp_path(stem)
                    self._export_to(target, tr("Preparazione del PDF…"))
                except Exception as e:
                    QMessageBox.critical(self, tr("Errore preparazione PDF"), str(e))
                    return True
            try:
                with busy():
                    launch_arubasign(target)
            except Exception as e:
                QMessageBox.critical(self, tr("Errore avvio Aruba Sign"), str(e))
                return True
            self._notify(tr("Aperto {name} in Aruba Sign.").format(name=target.name))
            return True

        cfg = dlg.build_sign_config()
        # An unmodified file is signed as it is, so earlier signatures stay valid
        original = self.model.unmodified_file_bytes()
        if self.model.was_encrypted and cfg.format == "pades":
            original = None
        if original is None and not self._confirm_losses():
            return True

        cur = self.model.current_path
        cfg.data_name = cur.name if cur else tr("documento.pdf")
        if cfg.format == "asics":
            name = f"{Path(cfg.data_name).stem}.asics"
            title, kind, ext = tr("Salva contenitore ASiC-S"), tr("Contenitore ASiC-S (*.asics)"), ".asics"
        elif cfg.format == "cades":
            name = f"{cur.name if cur else tr('documento.pdf')}.p7m"
            title, kind, ext = tr("Salva busta firmata (CAdES)"), tr("Busta firmata (*.p7m)"), ".p7m"
        else:
            name = tr("{value}_firmato.pdf").format(value=cur.stem if cur else tr('documento'))
            title, kind, ext = tr("Salva PDF firmato (PAdES)"), tr("File PDF (*.pdf)"), ".pdf"
        chosen, _ = QFileDialog.getSaveFileName(
            self, title, str(cur.with_name(name)) if cur else name, kind
        )
        if not chosen:
            return True
        if not chosen.lower().endswith(ext):
            chosen += ext
        out_path = Path(chosen)

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tmp_in = Path(tf.name)
        try:
            if original is not None:
                tmp_in.write_bytes(original)
            else:
                self._export_to(tmp_in, tr("Preparazione del PDF…"))
            run_task(self, tr("Firma in corso…"), lambda: sign_pdf_pkcs11(tmp_in, out_path, cfg))
        except Exception as e:
            if type(e).__name__.startswith("Pin"):
                dlg.forget_pins()  # never send a wrong PIN twice: the card would lock
            QMessageBox.critical(
                self, tr("Errore firma digitale"), tr("Firma non riuscita.\n\n{value}").format(value=explain_error(e))
            )
            return False
        finally:
            tmp_in.unlink(missing_ok=True)

        self._notify(tr("Firmato: {name}").format(name=out_path.name))
        what = {
            "pades": tr("Il documento è stato firmato in formato PAdES (SHA-256)"),
            "cades": tr("Il PDF è stato chiuso in una busta firmata CAdES (SHA-256)"),
            "asics": tr("Il PDF è stato chiuso con la sua firma in un contenitore ASiC-S (SHA-256)"),
        }[cfg.format]
        QMessageBox.information(
            self,
            tr("Firma completata"),
            tr("{what} e salvato in:\n{out_path}").format(what=what, out_path=out_path)
            + (tr("\n\nMarca temporale: {value}").format(value=QUrl(cfg.tsa_url).host()) if cfg.tsa_url else ""),
        )
        return True

    # --- Page Manipulation ---

    def _on_page_selected(self, row: int) -> None:
        if self._syncing_lists:
            return
        self._syncing_lists = True
        try:
            self._current_page = row
            if self.thumb_list.currentRow() != row:
                self.thumb_list.setCurrentRow(row)
            if self.page_grid.currentRow() != row:
                self.page_grid.setCurrentRow(row)
        finally:
            self._syncing_lists = False
        self.canvas.set_page(row)
        self._sync_search_highlights()
        self._update_actions_state()

    def _on_pages_reordered(self, new_ids: list[str]) -> None:
        if self._sign_dialog is not None:
            self._refresh_thumbnails()  # pages stay as they are while placing the signature
            return
        self.model.reorder_pages(new_ids)
        active_list = self.page_grid if self.right_stack.currentIndex() == 1 else self.thumb_list
        cur_item = active_list.currentItem()
        cur_id = cur_item.data(Qt.ItemDataRole.UserRole) if cur_item else None
        target = 0
        for i, p in enumerate(self.model.pages):
            if p.id == cur_id:
                target = i
                break
        self._refresh_thumbnails(select_index=target)

    def _move_current_page(self, delta: int) -> None:
        if self._current_page < 0:
            return
        new_idx = self._current_page + delta
        if 0 <= new_idx < len(self.model.pages):
            self.model.move_page(self._current_page, new_idx)
            self._refresh_thumbnails(select_index=new_idx)

    def _selected_page_indices(self) -> list[int]:
        if self.right_stack.currentIndex() == 1:
            rows = self.page_grid.selected_rows()
            if rows:
                return rows
        if 0 <= self._current_page < len(self.model.pages):
            return [self._current_page]
        return []

    def _rotate_current_page(self, delta: int) -> None:
        indices = self._selected_page_indices()
        if not indices:
            return
        if len(indices) == 1:
            self.model.rotate_page(indices[0], delta)
            self.canvas.rerender_page()
            self._refresh_single_thumbnail(indices[0])
        else:
            self.model.rotate_pages(indices, delta)
            self.canvas.rerender_page()
            for idx in indices:
                self._refresh_single_thumbnail(idx)
        self._update_actions_state()

    def _remove_current_page(self) -> None:
        indices = self._selected_page_indices()
        if not indices:
            return
        first_idx = indices[0]
        if len(indices) == 1:
            self.model.remove_page(first_idx)
        else:
            self.model.remove_pages(indices)
        self._refresh_thumbnails(select_index=min(first_idx, len(self.model.pages) - 1))

    def _show_page_context_menu(self, list_widget: QListWidget, pos) -> None:
        item = list_widget.itemAt(pos)
        if item is None or self._sign_dialog is not None:
            return
        row = list_widget.row(item)
        if not item.isSelected():
            list_widget.setCurrentRow(row)

        sel = self._selected_page_indices()
        n = len(sel)
        suffix = tr(" ({n} pagine)").format(n=n) if n > 1 else ""

        menu = QMenu(self)
        if list_widget is self.page_grid and n <= 1:
            menu.addAction(tr("Apri pagina nell'editor"), lambda: self._open_page_from_grid(row))
            menu.addSeparator()
        menu.addAction(tr("Ruota +90°{suffix}").format(suffix=suffix), lambda: self._rotate_current_page(90))
        menu.addAction(tr("Ruota -90°{suffix}").format(suffix=suffix), lambda: self._rotate_current_page(-90))
        menu.addAction(tr("Normalizza dimensione{suffix}...").format(suffix=suffix), self._dialog_normalize)
        menu.addSeparator()
        menu.addAction(tr("Inserisci file qui..."), lambda: self._dialog_insert())
        menu.addAction(tr("Estrai{suffix}...").format(suffix=suffix), self._dialog_extract)
        menu.addSeparator()
        menu.addAction(tr("Elimina{suffix}").format(suffix=suffix) if n > 1 else tr("Elimina pagina"), self._remove_current_page)
        menu.exec(list_widget.viewport().mapToGlobal(pos))

    # --- Whiteout & Tools ---

    def _set_tool(self, tool: str) -> None:
        t: ToolMode = tool  # type: ignore[assignment]
        if t in ("rect", "polygon"):
            self._last_draw_tool = t
        self.canvas.set_tool(t)
        self.whiteout_panel.set_active_tool_button(t)

    def _choose_color_dialog(self) -> None:
        initial = QColor(*self._whiteout_color)
        color = QColorDialog.getColor(initial, self, tr("Scegli colore whiteout"))
        if color.isValid():
            self._apply_color((color.red(), color.green(), color.blue()))

    def _apply_color(self, rgb: tuple[int, int, int]) -> None:
        self._whiteout_color = rgb
        self.canvas.set_whiteout_color(rgb)
        self.whiteout_panel.set_color_display(rgb, preview=False)
        if self.canvas.selected_id is not None and self._current_page >= 0:
            self.model.update_whiteout_color(self._current_page, self.canvas.selected_id, rgb)
            self.canvas.update()
            self._refresh_single_thumbnail(self._current_page)
            self._update_actions_state()

    def _on_hover_color_changed(self, rgb) -> None:
        if rgb is not None:
            self.whiteout_panel.set_color_display(rgb, preview=True)
        else:
            self.whiteout_panel.set_color_display(self._whiteout_color, preview=False)

    def _on_color_picked(self, rgb: tuple[int, int, int]) -> None:
        self._apply_color(rgb)
        hex_code = "#{:02X}{:02X}{:02X}".format(*rgb)
        self._notify(tr("Colore prelevato: {hex_code}").format(hex_code=hex_code))
        self._set_tool(self._last_draw_tool)

    def _on_whiteout_added(self, shape: WhiteoutShape) -> None:
        if self._current_page < 0:
            return
        self.model.add_whiteout(self._current_page, shape)
        self._refresh_single_thumbnail(self._current_page)
        self._update_actions_state()

    def _on_whiteout_selected(self, shape_id: str | None) -> None:
        self._update_actions_state()

    def _on_whiteout_moved(self, shape_id: str, du: float, dv: float) -> None:
        if self._current_page < 0:
            return
        self.model.translate_whiteout(self._current_page, shape_id, du, dv)
        self._refresh_single_thumbnail(self._current_page)
        self._update_actions_state()

    def _on_whiteout_delete(self, shape_id: str) -> None:
        if self._current_page < 0:
            return
        self.model.remove_whiteout(self._current_page, shape_id)
        self.canvas.update()
        self._refresh_single_thumbnail(self._current_page)
        self._update_actions_state()

    def _delete_selected_whiteout(self) -> None:
        sid = self.canvas.selected_id
        if sid is not None:
            self.canvas.set_selected_id(None)
            self._on_whiteout_delete(sid)

    def _clear_current_whiteouts(self) -> None:
        if self._current_page < 0:
            return
        self.canvas.cancel_in_progress()
        self.model.clear_page_whiteouts(self._current_page)
        self.canvas.update()
        self._refresh_single_thumbnail(self._current_page)
        self._update_actions_state()

    def _apply_whiteouts(self, mode: str, dpi: int) -> None:
        if self._current_page < 0:
            return
        # If the user left a polygon open with >= 3 points, close it first
        self.canvas.commit_pending_polygon()
        apply_mode: ApplyMode = "rasterize" if mode == "rasterize" else "overlay"
        ok = self.model.apply_whiteouts_to_page(
            self._current_page, mode=apply_mode, raster_dpi=dpi
        )
        if ok:
            self.canvas.set_selected_id(None)
            self.canvas.rerender_page()
            self._refresh_single_thumbnail(self._current_page)
            self._update_actions_state()
            label = tr("rasterizzato ({dpi} DPI)").format(dpi=dpi) if apply_mode == "rasterize" else tr("layer vettoriale")
            self._notify(tr("Whiteout applicato alla pagina {page} ({label}).").format(page=self._current_page + 1, label=label))

    # --- Undo / Redo & Zoom ---

    def _undo(self) -> None:
        if self.model.undo():
            self._refresh_thumbnails()

    def _redo(self) -> None:
        if self.model.redo():
            self._refresh_thumbnails()

    def _on_zoom_factor(self, factor: float) -> None:
        self.canvas.set_zoom(self.canvas.zoom * factor)
        self.lbl_zoom.setText(f" {int(round(self.canvas.zoom * 100))}% ")

    def _fit_width(self) -> None:
        if self._current_page < 0 or self._current_page >= len(self.model.pages):
            return
        w_pt, _ = self.model.get_page_size(self._current_page)
        self.canvas.set_zoom(self._fit_width_zoom(w_pt))
        self._update_zoom_label()

    def _fit_width_zoom(self, w_pt: float) -> float:
        avail = max(200, self.scroll_area.viewport().width() - 56)
        return avail / max(w_pt, 1.0)

    def _update_zoom_label(self) -> None:
        self.lbl_zoom.setText(f" {int(round(self.canvas.zoom * 100))}% ")

    # --- Drag & Drop files onto window ---

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in ALL_SUPPORTED_EXTS:
                    event.acceptProposedAction()
                    return

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = [
            Path(url.toLocalFile())
            for url in event.mimeData().urls()
            if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in ALL_SUPPORTED_EXTS
        ]
        if not paths or self._sign_dialog is not None:
            return
        if not self.model.pages and len(paths) == 1 and paths[0].suffix.lower() == ".pdf":
            self._load_pdf(paths[0])
        else:
            self._dialog_insert(preselected=paths)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.canvas.commit_text_box()
        if self._confirm_discard_if_dirty():
            self._save_layout()
            self.model.close()
            event.accept()
        else:
            event.ignore()
