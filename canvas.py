# SPDX-License-Identifier: GPL-3.0-only
"""Interactive PDF page canvas with rectangle/polygon whiteout and eyedropper."""

from __future__ import annotations

import copy
import html
import math
import time
from typing import Literal

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPixmap,
    QPolygonF,
    QWheelEvent,
    QTextCursor,
)
from PyQt6.QtWidgets import QApplication, QMenu, QScrollArea, QWidget

from i18n import tr
from pdf_engine import (
    FormField,
    PDFDocumentModel,
    TextItem,
    WhiteoutShape,
    display_to_source,
    source_to_display,
    text_box,
)
from text_box import BoxEditor, TextBar, field_editor_text, make_field_editor

ToolMode = Literal["select", "rect", "polygon", "eyedropper", "crop", "text", "signature"]


class PageCanvas(QWidget):
    """Renders a single PDF page with interactive whiteout overlays."""

    whiteout_added = pyqtSignal(object)  # WhiteoutShape
    whiteout_selected = pyqtSignal(object)  # shape_id: str | None
    whiteout_moved = pyqtSignal(str, float, float)  # shape_id, du, dv
    whiteout_delete_requested = pyqtSignal(str)  # shape_id
    color_picked = pyqtSignal(tuple)  # (r, g, b)
    hover_color_changed = pyqtSignal(object)  # (r, g, b) | None
    crop_rect_changed = pyqtSignal(tuple)  # (x1, y1, x2, y2) display-normalized
    crop_apply_requested = pyqtSignal()
    zoom_requested = pyqtSignal(float)  # factor
    page_step_requested = pyqtSignal(int)  # +1 next page, -1 prev page
    status_hint = pyqtSignal(str)
    text_copied = pyqtSignal()
    text_committed = pyqtSignal(int, object, bool)  # page index, TextItem, is new
    text_delete_requested = pyqtSignal(int, str)  # page index, text id
    form_value_set = pyqtSignal(int, object, object)  # page index, FormField, new value
    text_tool_closed = pyqtSignal()
    signature_box_changed = pyqtSignal(bool)  # a signature box is on the page
    signature_cancelled = pyqtSignal()
    link_activated = pyqtSignal(object)  # page index (int) or address (str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._model: PDFDocumentModel | None = None
        self._page_index: int = -1
        self._zoom: float = 1.25
        self._page_image: QImage | None = None
        self._page_pixmap: QPixmap | None = None

        # Text/vector view: hide images and show the OCR layer
        self._vector_only: bool = False
        self._page_message: str = ""

        self._tool: ToolMode = "select"
        self._whiteout_color: tuple[int, int, int] = (255, 255, 255)
        self._show_outlines: bool = True
        self._selected_id: str | None = None

        # Added texts: drawn on their own layer, above whiteouts
        self._texts_image: QImage | None = None
        # The selected box: a working copy, written to the document when it is left
        self._box: TextItem | None = None
        self._box_original: TextItem | None = None  # None for a box just drawn
        self._box_image: QImage | None = None
        self._box_editor: BoxEditor | None = None  # present while typing
        self._box_drag: str | None = None  # "move" | "left" | "right"
        self._box_drag_start: tuple | None = None
        self._box_was_selected = False
        self._draw_start: QPointF | None = None  # drawing a new box
        self._draw_end: QPointF | None = None
        self._text_style: dict = {
            "family": "Sans", "size": 12.0, "bold": False, "color": (0, 0, 0)
        }
        self._stamp_preview = None  # (width, height) in points -> PNG of the signature box
        self._text_bar = TextBar(self)
        self._text_bar.style_changed.connect(self._on_bar_style)
        self._text_bar.delete_clicked.connect(self.delete_text_box)
        self._text_bar.hide()
        QApplication.instance().focusChanged.connect(self._on_focus_changed)

        # Fillable form fields of the current page, and the one being typed in
        self._fields: list[FormField] = []
        self._field: FormField | None = None
        self._field_editor: QWidget | None = None

        # Links of the current page and where the mouse was pressed
        self._links: list = []
        self._press_pos: QPointF | None = None

        # Interaction state
        self._margin = 20
        self._rect_start: QPointF | None = None
        self._rect_current: QPointF | None = None
        self._poly_points: list[QPointF] = []
        self._mouse_pos: QPointF | None = None

        # Dragging a selected whiteout
        self._dragging_shape_id: str | None = None
        self._drag_start_widget: QPointF | None = None
        self._drag_delta_widget: QPointF = QPointF(0, 0)

        # Eyedropper hover color
        self._hover_rgb: tuple[int, int, int] | None = None

        # Vector text selection
        self._selecting_text: bool = False
        self._text_sel_start_src: tuple[float, float] | None = None
        self._text_sel_rects: list[tuple[float, float, float, float]] = []
        self._selected_text: str = ""

        # Search highlights on current page (source normalized rects)
        self._search_rects: list[tuple[float, float, float, float]] = []
        self._active_search_idx: int = -1

        # Interactive crop state (displayed normalized [x1, y1, x2, y2])
        self._crop_rect: list[float] | None = None
        self._crop_drag_mode: str | None = None  # handle name, "move", or "new"
        self._crop_drag_origin: QPointF | None = None
        self._crop_rect_orig: list[float] | None = None

    # --- Public API ---

    def set_document(self, model: PDFDocumentModel) -> None:
        self._model = model

    def set_vector_only(self, enabled: bool) -> None:
        if enabled != self._vector_only:
            self._vector_only = enabled
            self.rerender_page()

    def set_page(self, page_index: int) -> None:
        self.commit_text_box()
        self._discard_signature_box()
        self._page_index = page_index
        self._selected_id = None
        self.clear_text_selection()
        self.cancel_in_progress()
        self.rerender_page()

    def clear_text_selection(self) -> None:
        self._selecting_text = False
        self._text_sel_start_src = None
        self._text_sel_rects.clear()
        self._selected_text = ""
        self.update()

    def selected_text(self) -> str:
        return self._selected_text

    def copy_selected_text(self) -> bool:
        if self._selected_text:
            QApplication.clipboard().setText(self._selected_text)
            self.status_hint.emit(tr("Testo copiato negli appunti."))
            self.text_copied.emit()
            return True
        return False

    def set_search_highlights(
        self,
        rects_norm: list[tuple[float, float, float, float]],
        active_index: int = -1,
    ) -> None:
        self._search_rects = list(rects_norm)
        self._active_search_idx = active_index
        self.update()

    def set_zoom(self, zoom: float) -> None:
        zoom = max(0.25, min(5.0, zoom))
        if abs(zoom - self._zoom) > 1e-4:
            self._zoom = zoom
            self.rerender_page()

    @property
    def zoom(self) -> float:
        return self._zoom

    def set_tool(self, tool: ToolMode) -> None:
        self.commit_text_box()
        self._discard_signature_box()
        self._draw_start = self._draw_end = None
        self._tool = tool
        self.cancel_in_progress()
        if tool == "select":
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.status_hint.emit(tr("Seleziona un whiteout per spostarlo o eliminarlo (Canc)."))
        elif tool == "rect":
            self.setCursor(Qt.CursorShape.CrossCursor)
            self.status_hint.emit(tr("Trascina sulla pagina per disegnare un whiteout rettangolare."))
        elif tool == "polygon":
            self.setCursor(Qt.CursorShape.CrossCursor)
            self.status_hint.emit(
                tr("Clicca per aggiungere vertici • Doppio clic / Invio / clic sul 1° punto per chiudere • Tasto destro per annullare l'ultimo punto.")
            )
        elif tool == "eyedropper":
            self.setCursor(Qt.CursorShape.CrossCursor)
            self.status_hint.emit(tr("Clicca su un punto della pagina per prelevare il colore."))
        elif tool in ("text", "signature"):
            self.setCursor(Qt.CursorShape.CrossCursor)
        elif tool == "crop":
            self.setCursor(Qt.CursorShape.CrossCursor)
            self._crop_rect = [0.06, 0.06, 0.94, 0.94]
            self.crop_rect_changed.emit(tuple(self._crop_rect))
            self.status_hint.emit(tr("Trascina le maniglie o disegna il riquadro di ritaglio, poi clicca Applica."))
        if tool != "crop":
            self._crop_rect = None
            self._crop_drag_mode = None
        self.update()

    def crop_rect_norm(self) -> tuple[float, float, float, float] | None:
        if self._crop_rect is None:
            return None
        x1, y1, x2, y2 = self._crop_rect
        return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))

    def reset_crop_rect(self) -> None:
        if self._tool == "crop":
            self._crop_rect = [0.06, 0.06, 0.94, 0.94]
            self.crop_rect_changed.emit(tuple(self._crop_rect))
            self.update()

    def set_whiteout_color(self, rgb: tuple[int, int, int]) -> None:
        self._whiteout_color = rgb
        self.update()

    def set_show_outlines(self, show: bool) -> None:
        self._show_outlines = show
        self.update()

    def set_selected_id(self, shape_id: str | None) -> None:
        self._selected_id = shape_id
        self.update()

    @property
    def selected_id(self) -> str | None:
        return self._selected_id

    def cancel_in_progress(self) -> None:
        self._rect_start = None
        self._rect_current = None
        self._poly_points.clear()
        self._dragging_shape_id = None
        self._drag_start_widget = None
        self._drag_delta_widget = QPointF(0, 0)
        self._hover_rgb = None
        self.hover_color_changed.emit(None)
        self.update()

    def has_in_progress_polygon(self) -> bool:
        return len(self._poly_points) >= 3

    def commit_pending_polygon(self) -> bool:
        if len(self._poly_points) >= 3:
            self._commit_polygon()
            return True
        return False

    def rerender_page(self) -> None:
        if (
            self._model is None
            or self._page_index < 0
            or self._page_index >= len(self._model.pages)
        ):
            self._page_image = None
            self._page_pixmap = None
            self._texts_image = None
            self._links = []
            self._fields = []
            self.setFixedSize(400, 300)
            self.update()
            return

        dpr = self.devicePixelRatioF() or 1.0
        render_scale = self._zoom * dpr
        self._page_message = ""
        rendered = None
        if self._vector_only:
            try:
                rendered = self._model.render_page_rgb(
                    self._page_index, scale=render_scale, vector_only=True
                )
                if rendered[0].count(255) == len(rendered[0]):
                    self._page_message = (
                        tr("Nessun testo o elemento vettoriale in questa pagina.\n"
                        "Se è una scansione, serve prima l'OCR.")
                    )
            except Exception:
                self._page_message = (
                    tr("Vista testo/vettoriale non disponibile per questa pagina:\n"
                    "è mostrata la pagina normale.")
                )
        if rendered is None:
            rendered = self._model.render_page_rgb(
                self._page_index, scale=render_scale, include_whiteouts=False
            )
        raw, w, h, stride = rendered
        # Copy buffer so QImage owns its memory safely
        img = QImage(raw, w, h, stride, QImage.Format.Format_RGB888).copy()
        # Very large pages are rendered below the requested scale: stretch them back,
        # so the page keeps its on-screen size
        page_w, _ = self._model.get_page_size(self._page_index)
        wanted_w = page_w * render_scale
        if wanted_w - w > 2:
            dpr = dpr * w / wanted_w
        img.setDevicePixelRatio(dpr)
        self._page_image = img
        self._page_pixmap = QPixmap.fromImage(img)

        logical_w = int(round(w / dpr))
        logical_h = int(round(h / dpr))
        self.setFixedSize(logical_w + 2 * self._margin, logical_h + 2 * self._margin)
        try:
            self._links = self._model.page_links(self._page_index)
        except Exception:
            self._links = []
        try:
            self._fields = self._model.form_fields(self._page_index)
        except Exception:
            self._fields = []
        self._place_field_editor()
        self.refresh_texts()

    # --- Form filling ---

    def _field_polygon(self, field: FormField) -> QPolygonF:
        u1, v1, u2, v2 = field.rect
        rot = self._current_rotation()
        return QPolygonF(
            [
                self._display_norm_to_widget(*source_to_display(u, v, rot))
                for u, v in ((u1, v1), (u2, v1), (u2, v2), (u1, v2))
            ]
        )

    def _field_at(self, pos: QPointF) -> FormField | None:
        for f in self._fields:
            if self._field_polygon(f).boundingRect().contains(pos):
                return f
        return None

    def _use_field(self, field: FormField) -> None:
        """React to a click on a field: toggle it, list its choices or start typing."""
        if field.kind in ("check", "radio"):
            self.form_value_set.emit(self._page_index, field, not field.value)
        elif field.kind == "choice":
            menu = QMenu(self)
            for text in field.items:
                act = menu.addAction(text.replace("&", "&&") or "—")
                act.setData(text)
                act.setCheckable(True)
                act.setChecked(text == field.value)
            corner = self._field_polygon(field).boundingRect().bottomLeft().toPoint()
            chosen = menu.exec(self.mapToGlobal(corner))
            if chosen is not None:
                self.form_value_set.emit(self._page_index, field, chosen.data())
        else:
            self._type_in_field(field)

    def _type_in_field(self, field: FormField) -> None:
        self._field = field
        self._field_editor = make_field_editor(field, self)
        self._field_editor.installEventFilter(self)
        self._place_field_editor()
        self._field_editor.show()
        self._field_editor.setFocus()

    def _place_field_editor(self) -> None:
        if self._field_editor is None or self._field is None:
            return
        area = self._field_polygon(self._field).boundingRect()
        size = 12.0 * self._px_per_pt()
        if not self._field.multiline:
            size = min(size, area.height() * 0.68)
        font = self._field_editor.font()
        font.setPixelSize(max(6, round(size)))
        self._field_editor.setFont(font)
        self._field_editor.setGeometry(area.toRect())

    def _close_field(self, save: bool) -> FormField | None:
        """Stop typing in a field; returns it if there was one."""
        field, editor = self._field, self._field_editor
        self._field = self._field_editor = None
        if editor is None:
            return None
        value = field_editor_text(editor)
        editor.removeEventFilter(self)
        editor.hide()
        editor.deleteLater()
        if save and value != field.value:
            self.form_value_set.emit(self._page_index, field, value)
        return field

    def _next_field(self, step: int) -> None:
        """Tab and Shift+Tab: save and move to the next text field of the page."""
        current = self._close_field(save=True)
        texts = [f for f in self._fields if f.kind == "text"]
        ids = [f.id for f in texts]
        if current is not None and current.id in ids and len(ids) > 1:
            self._type_in_field(texts[(ids.index(current.id) + step) % len(ids)])
        else:
            self.setFocus()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self._field_editor and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                self._next_field(1 if key == Qt.Key.Key_Tab else -1)
                return True
            if key == Qt.Key.Key_Escape:
                self._close_field(save=False)
                self.setFocus()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not self._field.multiline:
                self._close_field(save=True)
                self.setFocus()
                return True
        return super().eventFilter(obj, event)

    # --- Added texts & links ---

    def _texts_layer(self, texts: list[TextItem]) -> QImage | None:
        if self._model is None or self._page_image is None:
            return None
        w, h = self._page_image.width(), self._page_image.height()
        layer = self._model.render_texts_argb(self._page_index, texts, w, h)
        if layer is None:
            return None
        fmt = QImage.Format.Format_ARGB32_Premultiplied
        img = QImage(layer[0], w, h, layer[1], fmt).copy()
        img.setDevicePixelRatio(self._page_image.devicePixelRatio())
        return img

    def refresh_texts(self) -> None:
        """Redraw the added texts; the selected box is on a layer of its own."""
        self._texts_image = None
        if self._model is not None and 0 <= self._page_index < len(self._model.pages):
            active = self._box.id if self._box is not None else None
            texts = [t for t in self._model.pages[self._page_index].texts if t.id != active]
            self._texts_image = self._texts_layer(texts)
        self._refresh_box()

    # --- Signature box ---

    def start_signature(self, preview) -> None:
        """Let the user draw the signature box; `preview` draws its content."""
        self.set_tool("signature")
        self._stamp_preview = preview

    def _discard_signature_box(self) -> None:
        if self._box is not None and self._box.kind == "signature":
            self._drop_box()
            self.signature_box_changed.emit(False)
            self.refresh_texts()

    def signature_rect(self) -> tuple[int, tuple[float, float, float, float]] | None:
        """Page index and box, in 0..1 of the page as it is displayed."""
        if self._box is None or self._box.kind != "signature":
            return None
        w_pt, h_pt = self._model.get_page_size(self._page_index)
        x, y = source_to_display(self._box.u, self._box.v, self._current_rotation())
        w = min(1.0, self._box.width / w_pt)
        h = min(1.0, self._box.width * self._box.ratio / h_pt)
        x, y = max(0.0, min(x, 1.0 - w)), max(0.0, min(y, 1.0 - h))
        return self._page_index, (x, y, x + w, y + h)

    def _refresh_box(self) -> None:
        """Redraw the selected box after a change of text, style, size or position."""
        self._box_image = None
        if self._box is not None and self._box.kind == "signature":
            self._box.image = self._stamp_preview(
                self._box.width, self._box.width * self._box.ratio
            )
            self._box_image = self._texts_layer([self._box])
            self.update()
            return
        if self._box is None:
            self._text_bar.hide()
        elif self._box_editor is not None:
            self._place_editor()
            self._place_bar()
        else:
            self._box_image = self._texts_layer([self._box])
            self._place_bar()
        self.update()

    def _px_per_pt(self) -> float:
        w_pt, _ = self._model.get_page_size(self._page_index)
        return self._page_rect_widget().width() / max(w_pt, 1e-6)

    def _display_angle(self, item: TextItem) -> float:
        return (item.angle + self._model.pages[self._page_index].rotation_delta) % 360

    def _text_anchor(self, item: TextItem) -> QPointF:
        return self._display_norm_to_widget(
            *source_to_display(item.u, item.v, self._current_rotation())
        )

    def _text_polygon(self, item: TextItem) -> QPolygonF:
        """Corners of an added text, in widget coordinates."""
        k, anchor = self._px_per_pt(), self._text_anchor(item)
        a = math.radians(self._display_angle(item))
        x0, y0, x1, y1 = text_box(item)
        return QPolygonF(
            [
                QPointF(
                    anchor.x() + (x * math.cos(a) - y * math.sin(a)) * k,
                    anchor.y() + (x * math.sin(a) + y * math.cos(a)) * k,
                )
                for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            ]
        )

    def _box_polygon(self) -> QPolygonF:
        """Frame of the selected box: the editor while typing, the text otherwise."""
        if self._box_editor is not None:
            return QPolygonF(QRectF(self._box_editor.geometry()))
        return self._text_polygon(self._box)

    def _box_handles(self) -> dict[str, QPointF]:
        p = self._box_polygon()
        if self._box.image:
            return {"top_left": p[0], "top_right": p[1], "bottom_right": p[2], "bottom_left": p[3]}
        return {"left": (p[0] + p[3]) / 2.0, "right": (p[1] + p[2]) / 2.0}

    def _text_at(self, pos: QPointF) -> TextItem | None:
        if self._model is None or not (0 <= self._page_index < len(self._model.pages)):
            return None
        for t in reversed(self._model.pages[self._page_index].texts):
            # Page numbers and stamps are managed from their dialogs, not by clicking
            if t.kind in ("text", "image") and self._text_polygon(t).containsPoint(
                pos, Qt.FillRule.OddEvenFill
            ):
                return t
        return None

    def _box_hit(self, pos: QPointF) -> str | None:
        """What a press at `pos` would grab on the selected box."""
        if self._box is None:
            return None
        rotated_editor = self._box_editor is not None and self._display_angle(self._box) != 0
        if not rotated_editor:
            for name, h in self._box_handles().items():
                if math.hypot(h.x() - pos.x(), h.y() - pos.y()) <= 9.0:
                    return name
        poly = self._box_polygon()
        # The band around the frame moves the box too, also while typing
        outline = QPainterPath()
        outline.addPolygon(poly)
        outline.closeSubpath()
        stroker = QPainterPathStroker()
        stroker.setWidth(16.0)
        if stroker.createStroke(outline).contains(pos) or poly.containsPoint(
            pos, Qt.FillRule.OddEvenFill
        ):
            return "move"
        return None

    def _select_text(self, item: TextItem) -> None:
        self.commit_text_box()
        self.clear_text_selection()
        self._selected_id = None
        self._box = copy.deepcopy(item)
        self._box_original = item
        self._text_bar.set_style(self._box)
        self.refresh_texts()

    def _start_new_box(self, a: QPointF, b: QPointF) -> None:
        """Create a box from the drawn rectangle (a simple click gives a standard one)."""
        self._discard_signature_box()
        page = self._page_rect_widget()
        r = QRectF(a, b).normalized().intersected(page)
        k = self._px_per_pt()
        width = r.width() / k
        rot = self._current_rotation()
        if self._tool == "signature":
            height = r.height() / k
            if width < 30.0 or height < 12.0:  # a simple click: standard size
                width, height = 210.0, 58.0
                width = min(width, page.width() / k)
                height = min(height, page.height() / k)
                r = QRectF(
                    min(a.x(), page.right() - width * k),
                    min(a.y(), page.bottom() - height * k),
                    width * k,
                    height * k,
                )
            u, v = display_to_source(*self._widget_to_display_norm(r.topLeft()), rot)
            self._box = TextItem(
                kind="signature", u=u, v=v, angle=-rot % 360, width=width, ratio=height / width
            )
            self._box_original = None
            self._refresh_box()
            self.signature_box_changed.emit(True)
            return
        if width < 24.0:
            r.moveTopLeft(a)
            width = max(24.0, min(220.0, (page.right() - a.x()) / k - 4.0))
        u, v = display_to_source(*self._widget_to_display_norm(r.topLeft()), rot)
        self.text_tool_closed.emit()  # back to the normal pointer: one box at a time
        self._box = TextItem(u=u, v=v, angle=-rot % 360, width=width, **self._text_style)
        self._box_original = None
        self._text_bar.set_style(self._box)
        self.edit_text_box()

    def place_image(self, data: bytes, natural_width: float, ratio: float) -> None:
        """Put a new image in the middle of the visible part of the page, selected."""
        self.commit_text_box()
        page = self._page_rect_widget()
        k = self._px_per_pt()
        width = min(natural_width, page.width() / k * 0.4, page.height() / k * 0.4 / ratio)
        view = QRectF(self.visibleRegion().boundingRect()).intersected(page)
        center = (view if not view.isEmpty() else page).center()
        corner = center - QPointF(width * k / 2.0, width * ratio * k / 2.0)
        rot = self._current_rotation()
        u, v = display_to_source(*self._widget_to_display_norm(corner), rot)
        self._box = TextItem(
            kind="image", u=u, v=v, angle=-rot % 360, width=width, image=data, ratio=ratio
        )
        self._box_original = None
        self._text_bar.set_style(self._box)
        self.refresh_texts()
        self.setFocus()

    def edit_text_box(self) -> None:
        """Type directly inside the selected box."""
        if self._box is None or self._box_editor is not None or self._box.image:
            return
        ed = BoxEditor(self)
        ed.setPlainText(self._box.text)
        ed.textChanged.connect(self._on_editor_text)
        ed.finished.connect(self._finish_from_keyboard)
        self._box_editor = ed
        self.refresh_texts()
        ed.show()
        self._refresh_box()  # measured again now that it is laid out
        ed.moveCursor(QTextCursor.MoveOperation.End)
        ed.setFocus()

    def _on_editor_text(self) -> None:
        self._box.text = self._box_editor.toPlainText()
        self._place_editor()
        self._place_bar()
        self.update()

    def _place_editor(self) -> None:
        ed, box, k = self._box_editor, self._box, self._px_per_pt()
        ed.apply_style(box, k)
        width = max(8, round(box.width * k))
        height = ed.fit_height(width)
        if self._display_angle(box) == 0:
            top_left = self._text_anchor(box).toPoint()
        else:  # sideways text is typed upright, over the place where it will go
            center = self._text_polygon(box).boundingRect().center().toPoint()
            top_left = center - QPoint(width // 2, height // 2)
        ed.setGeometry(QRect(top_left, QSize(width, height)))

    def _place_bar(self) -> None:
        bar = self._text_bar
        bar.adjustSize()
        area = self._box_polygon().boundingRect()
        view = self.visibleRegion().boundingRect()
        if view.isEmpty():
            view = self.rect()
        y = area.top() - bar.height() - 14
        if y < view.top():
            y = area.bottom() + 14
        x = max(view.left() + 4, min(area.left(), view.right() - bar.width() - 4))
        bar.move(int(x), int(min(y, self.height() - bar.height())))
        bar.show()
        bar.raise_()

    def _on_bar_style(self, style: dict) -> None:
        if self._box is None or self._box.image:
            return
        self._text_style = dict(style)
        for name, value in style.items():
            setattr(self._box, name, value)
        self._refresh_box()

    def _finish_from_keyboard(self) -> None:
        self.commit_text_box()
        self.setFocus()

    def _drop_box(self) -> tuple[TextItem | None, TextItem | None]:
        """Close the box and its controls; returns the working copy and the original."""
        box, original = self._box, self._box_original
        self._box = self._box_original = self._box_drag = self._box_drag_start = None
        if self._box_editor is not None:
            self._box_editor.hide()
            self._box_editor.deleteLater()
            self._box_editor = None
        return box, original

    def commit_text_box(self) -> None:
        """Leave the selected box or form field, writing its changes to the document."""
        self._close_field(save=True)
        if self._box is None or self._box.kind == "signature":
            return
        page = self._page_index
        box, original = self._drop_box()
        if box.is_empty:
            if original is not None:
                self.text_delete_requested.emit(page, box.id)
        elif original is None or box != original:
            self.text_committed.emit(page, box, original is None)
        self.refresh_texts()

    def delete_text_box(self) -> None:
        if self._box is None:
            return
        if self._box.kind == "signature":
            self._discard_signature_box()
            return
        page = self._page_index
        box, original = self._drop_box()
        if original is not None:
            self.text_delete_requested.emit(page, box.id)
        self.refresh_texts()
        self.setFocus()

    def _on_focus_changed(self, _old, new) -> None:
        """Clicking anywhere else in the window leaves the box."""
        if (self._box is None and self._field_editor is None) or new is None:
            return
        w = new
        while w is not None:
            if w is self or w is self._text_bar:
                return
            w = w.parentWidget()
        self.commit_text_box()

    def _drag_box_to(self, pos: QPointF) -> None:
        start, u, v, width, ratio = self._box_drag_start
        delta, box = pos - start, self._box
        a = math.radians(self._display_angle(box))
        if self._box_drag != "move":
            # Only the movement along the text line changes the width
            along = (delta.x() * math.cos(a) + delta.y() * math.sin(a)) / self._px_per_pt()
            if box.kind == "signature":  # corners, with free proportions
                across = (delta.y() * math.cos(a) - delta.x() * math.sin(a)) / self._px_per_pt()
                from_left, from_top = "left" in self._box_drag, "top" in self._box_drag
                w = max(30.0, width - along if from_left else width + along)
                h = width * ratio
                new_h = max(12.0, h - across if from_top else h + across)
                box.width, box.ratio = w, new_h / w
                k = self._px_per_pt()
                x = (width - w) * k if from_left else 0.0
                y = (h - new_h) * k if from_top else 0.0
                delta = QPointF(
                    x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
                )
                self._move_box_from(u, v, delta)
                return
            if box.image:  # corners: the opposite one stays still, proportions are kept
                from_left = "left" in self._box_drag
                box.width = max(8.0, width - along if from_left else width + along)
                k = self._px_per_pt()
                x = (width - box.width) * k if from_left else 0.0
                y = (width - box.width) * box.ratio * k if "top" in self._box_drag else 0.0
                delta = QPointF(
                    x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
                )
                self._move_box_from(u, v, delta)
                return
            if self._box_drag == "right":
                box.width = max(12.0, width + along)
                self._refresh_box()
                return
            along = min(along, width - 12.0)
            box.width = width - along
            shift = along * self._px_per_pt()
            delta = QPointF(shift * math.cos(a), shift * math.sin(a))
        self._move_box_from(u, v, delta)

    def _move_box_from(self, u: float, v: float, delta: QPointF) -> None:
        """Put the selected box at its starting point (u, v) plus `delta` pixels."""
        box = self._box
        r, rot = self._page_rect_widget(), self._current_rotation()
        du, dv = source_to_display(u, v, rot)
        x = max(0.0, min(1.0, du + delta.x() / max(r.width(), 1.0)))
        y = max(0.0, min(1.0, dv + delta.y() / max(r.height(), 1.0)))
        box.u, box.v = display_to_source(x, y, rot)
        self._refresh_box()

    def _press_on_box(self, pos: QPointF) -> bool:
        """Start moving or resizing a text box. False if there is none under the mouse."""
        hit = self._box_hit(pos)
        self._box_was_selected = hit is not None
        if hit is None and self._tool == "signature":
            return False
        if hit is None:
            item = self._text_at(pos)
            if item is None:
                self.commit_text_box()
                return False
            self._select_text(item)
            hit = "move"
        self._box_drag = hit
        self._box_drag_start = (
            pos, self._box.u, self._box.v, self._box.width, self._box.ratio
        )
        return True

    def _link_at(self, pos: QPointF) -> object:
        if not self._links or not self._page_rect_widget().contains(pos):
            return None
        u, v = display_to_source(*self._widget_to_display_norm(pos), self._current_rotation())
        for (u1, v1, u2, v2), target in self._links:
            if u1 <= u <= u2 and v1 <= v <= v2:
                return target
        return None

    # --- Coordinate Helpers ---

    def _page_rect_widget(self) -> QRectF:
        if self._page_pixmap is None:
            return QRectF()
        dpr = self._page_pixmap.devicePixelRatio() or 1.0
        w = self._page_pixmap.width() / dpr
        h = self._page_pixmap.height() / dpr
        return QRectF(self._margin, self._margin, w, h)

    def _widget_to_display_norm(self, pt: QPointF) -> tuple[float, float]:
        r = self._page_rect_widget()
        if r.width() <= 0 or r.height() <= 0:
            return 0.0, 0.0
        dx = max(0.0, min(1.0, (pt.x() - r.left()) / r.width()))
        dy = max(0.0, min(1.0, (pt.y() - r.top()) / r.height()))
        return dx, dy

    def _display_norm_to_widget(self, dx: float, dy: float) -> QPointF:
        r = self._page_rect_widget()
        return QPointF(r.left() + dx * r.width(), r.top() + dy * r.height())

    def _current_rotation(self) -> int:
        if (
            self._model is None
            or self._page_index < 0
            or self._page_index >= len(self._model.pages)
        ):
            return 0
        return self._model.pages[self._page_index].rotation_delta

    def _shape_widget_polygon(self, shape: WhiteoutShape) -> QPolygonF:
        rot = self._current_rotation()
        if shape.kind == "rect" and len(shape.points) >= 2:
            u1, v1, u2, v2 = shape.normalized_rect()
            corners_src = [(u1, v1), (u2, v1), (u2, v2), (u1, v2)]
            pts = [
                self._display_norm_to_widget(*source_to_display(u, v, rot))
                for u, v in corners_src
            ]
            return QPolygonF(pts)
        pts = [
            self._display_norm_to_widget(*source_to_display(u, v, rot))
            for u, v in shape.points
        ]
        return QPolygonF(pts)

    def _sample_color_at(self, pt: QPointF) -> tuple[int, int, int] | None:
        if self._page_image is None:
            return None
        r = self._page_rect_widget()
        if not r.contains(pt):
            return None
        dpr = self._page_image.devicePixelRatio() or 1.0
        px = int((pt.x() - r.left()) * dpr)
        py = int((pt.y() - r.top()) * dpr)
        px = max(0, min(self._page_image.width() - 1, px))
        py = max(0, min(self._page_image.height() - 1, py))
        c = self._page_image.pixelColor(px, py)
        return (c.red(), c.green(), c.blue())

    def _hit_test_shape(self, pt: QPointF) -> str | None:
        if (
            self._model is None
            or self._page_index < 0
            or self._page_index >= len(self._model.pages)
        ):
            return None
        shapes = self._model.pages[self._page_index].whiteouts
        for shape in reversed(shapes):
            poly = self._shape_widget_polygon(shape)
            if poly.containsPoint(pt, Qt.FillRule.OddEvenFill):
                return shape.id
        return None

    def _crop_widget_rect(self) -> QRectF:
        if self._crop_rect is None:
            return QRectF()
        x1, y1, x2, y2 = self._crop_rect
        p1 = self._display_norm_to_widget(min(x1, x2), min(y1, y2))
        p2 = self._display_norm_to_widget(max(x1, x2), max(y1, y2))
        return QRectF(p1, p2)

    def _crop_handles(self, cr: QRectF) -> dict[str, QPointF]:
        cx = (cr.left() + cr.right()) * 0.5
        cy = (cr.top() + cr.bottom()) * 0.5
        return {
            "tl": cr.topLeft(),
            "t": QPointF(cx, cr.top()),
            "tr": cr.topRight(),
            "r": QPointF(cr.right(), cy),
            "br": cr.bottomRight(),
            "b": QPointF(cx, cr.bottom()),
            "bl": cr.bottomLeft(),
            "l": QPointF(cr.left(), cy),
        }

    def _hit_test_crop(self, pt: QPointF) -> str | None:
        cr = self._crop_widget_rect()
        if cr.isEmpty():
            return None
        for name, hp in self._crop_handles(cr).items():
            if abs(pt.x() - hp.x()) <= 8.0 and abs(pt.y() - hp.y()) <= 8.0:
                return name
        if cr.contains(pt):
            return "move"
        return None

    # --- Painting ---

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor(42, 44, 48))

        if self._page_pixmap is None or self._model is None:
            painter.setPen(QColor(170, 175, 185))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                tr("Apri un PDF o trascina un file PDF / immagine qui"),
            )
            return

        page_rect = self._page_rect_widget()

        # Subtle drop shadow
        painter.fillRect(
            page_rect.translated(4, 4),
            QColor(0, 0, 0, 80),
        )
        # Draw PDF page
        painter.drawPixmap(page_rect.topLeft(), self._page_pixmap)
        if self._page_message:
            box = page_rect.adjusted(12, 12, -12, -12)
            box.setHeight(min(box.height(), 64.0))
            painter.fillRect(box, QColor(255, 243, 205))
            painter.setPen(QColor(102, 77, 3))
            painter.drawText(
                box,
                int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                self._page_message,
            )

        # Tint the fields that can be filled in
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(70, 130, 255, 34)))
        for f in self._fields:
            painter.drawPolygon(self._field_polygon(f))

        # Draw search match highlights
        if self._search_rects:
            rot = self._current_rotation()
            for idx, (u1, v1, u2, v2) in enumerate(self._search_rects):
                corners = [(u1, v1), (u2, v1), (u2, v2), (u1, v2)]
                poly = QPolygonF(
                    [self._display_norm_to_widget(*source_to_display(u, v, rot)) for u, v in corners]
                )
                if idx == self._active_search_idx:
                    painter.setBrush(QBrush(QColor(255, 165, 0, 145)))
                    painter.setPen(QPen(QColor(220, 110, 0), 1.5))
                else:
                    painter.setBrush(QBrush(QColor(255, 225, 0, 110)))
                    painter.setPen(Qt.PenStyle.NoPen)
                painter.drawPolygon(poly)

        # Draw vector text selection highlights
        if self._text_sel_rects:
            rot = self._current_rotation()
            painter.setBrush(QBrush(QColor(51, 153, 255, 95)))
            painter.setPen(Qt.PenStyle.NoPen)
            for u1, v1, u2, v2 in self._text_sel_rects:
                corners = [(u1, v1), (u2, v1), (u2, v2), (u1, v2)]
                poly = QPolygonF(
                    [self._display_norm_to_widget(*source_to_display(u, v, rot)) for u, v in corners]
                )
                painter.drawPolygon(poly)

        # Draw committed whiteouts
        if 0 <= self._page_index < len(self._model.pages):
            for shape in self._model.pages[self._page_index].whiteouts:
                poly = self._shape_widget_polygon(shape)
                if shape.id == self._dragging_shape_id:
                    poly.translate(self._drag_delta_widget)

                fill_color = QColor(*shape.color)
                painter.setBrush(QBrush(fill_color))
                if shape.id == self._selected_id:
                    pen = QPen(QColor(0, 136, 255), 2.0, Qt.PenStyle.SolidLine)
                    painter.setPen(pen)
                elif self._show_outlines:
                    pen = QPen(QColor(220, 60, 60, 160), 1.0, Qt.PenStyle.DashLine)
                    painter.setPen(pen)
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                painter.drawPolygon(poly)

        # Draw added texts above whiteouts, and the frame of the selected one
        if self._texts_image is not None:
            painter.drawImage(page_rect.topLeft(), self._texts_image)
        if self._box is not None:
            if self._box_image is not None:
                painter.drawImage(page_rect.topLeft(), self._box_image)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(0, 136, 255), 1.5))
            painter.drawPolygon(self._box_polygon())
            painter.setBrush(QBrush(Qt.GlobalColor.white))
            for h in self._box_handles().values():
                painter.drawEllipse(h, 5.0, 5.0)
        if self._draw_start is not None and self._draw_end is not None:
            painter.setBrush(QBrush(QColor(0, 136, 255, 30)))
            painter.setPen(QPen(QColor(0, 136, 255), 1.5, Qt.PenStyle.DashLine))
            painter.drawRect(QRectF(self._draw_start, self._draw_end).normalized())

        # Draw in-progress rectangle
        if self._tool == "rect" and self._rect_start is not None and self._rect_current is not None:
            r = QRectF(self._rect_start, self._rect_current).normalized()
            c = QColor(*self._whiteout_color)
            c.setAlpha(210)
            painter.setBrush(QBrush(c))
            painter.setPen(QPen(QColor(0, 136, 255), 1.5, Qt.PenStyle.DashLine))
            painter.drawRect(r)

        # Draw in-progress polygon
        if self._tool == "polygon" and self._poly_points:
            preview_pts = list(self._poly_points)
            if self._mouse_pos is not None:
                preview_pts.append(self._mouse_pos)
            if len(preview_pts) >= 3:
                c = QColor(*self._whiteout_color)
                c.setAlpha(180)
                painter.setBrush(QBrush(c))
            else:
                painter.setBrush(Qt.BrushStyle.NoBrush)

            painter.setPen(QPen(QColor(0, 136, 255), 1.75, Qt.PenStyle.DashLine))
            if len(preview_pts) >= 3:
                painter.drawPolygon(QPolygonF(preview_pts))
            else:
                path = QPainterPath(preview_pts[0])
                for p in preview_pts[1:]:
                    path.lineTo(p)
                painter.drawPath(path)

            # Draw vertex handles
            for i, vp in enumerate(self._poly_points):
                if i == 0 and len(self._poly_points) >= 3 and self._mouse_pos is not None:
                    dist = math.hypot(vp.x() - self._mouse_pos.x(), vp.y() - self._mouse_pos.y())
                    if dist <= 12.0:
                        painter.setBrush(QBrush(QColor(0, 200, 100)))
                        painter.setPen(QPen(Qt.GlobalColor.white, 1.5))
                        painter.drawEllipse(vp, 6.5, 6.5)
                        continue
                painter.setBrush(QBrush(QColor(0, 136, 255)))
                painter.setPen(QPen(Qt.GlobalColor.white, 1.5))
                painter.drawEllipse(vp, 4.0, 4.0)

        # Draw interactive crop overlay (darkened outside + 8 resize handles)
        if self._tool == "crop" and self._crop_rect is not None:
            cr = self._crop_widget_rect().intersected(page_rect)
            mask_color = QColor(0, 0, 0, 130)
            painter.fillRect(QRectF(page_rect.left(), page_rect.top(), page_rect.width(), max(0.0, cr.top() - page_rect.top())), mask_color)
            painter.fillRect(QRectF(page_rect.left(), cr.bottom(), page_rect.width(), max(0.0, page_rect.bottom() - cr.bottom())), mask_color)
            painter.fillRect(QRectF(page_rect.left(), cr.top(), max(0.0, cr.left() - page_rect.left()), cr.height()), mask_color)
            painter.fillRect(QRectF(cr.right(), cr.top(), max(0.0, page_rect.right() - cr.right()), cr.height()), mask_color)

            painter.setPen(QPen(QColor(255, 255, 255, 90), 1.0, Qt.PenStyle.DashLine))
            for frac in (1 / 3, 2 / 3):
                gx = cr.left() + cr.width() * frac
                gy = cr.top() + cr.height() * frac
                painter.drawLine(QPointF(gx, cr.top()), QPointF(gx, cr.bottom()))
                painter.drawLine(QPointF(cr.left(), gy), QPointF(cr.right(), gy))

            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(51, 153, 255), 2.0))
            painter.drawRect(cr)

            painter.setBrush(QBrush(Qt.GlobalColor.white))
            painter.setPen(QPen(QColor(25, 118, 210), 1.5))
            for hp in self._crop_handles(cr).values():
                painter.drawRect(QRectF(hp.x() - 4.5, hp.y() - 4.5, 9.0, 9.0))

        # Draw eyedropper color preview badge near cursor
        if self._tool == "eyedropper" and self._mouse_pos is not None and self._hover_rgb is not None:
            mx, my = self._mouse_pos.x(), self._mouse_pos.y()
            badge = QRectF(mx + 16, my + 16, 86, 28)
            if badge.right() > self.width() - 6:
                badge.moveRight(mx - 16)
            if badge.bottom() > self.height() - 6:
                badge.moveBottom(my - 16)
            painter.setBrush(QBrush(QColor(28, 30, 34, 235)))
            painter.setPen(QPen(QColor(120, 125, 135), 1.0))
            painter.drawRoundedRect(badge, 6, 6)

            swatch = QRectF(badge.left() + 6, badge.top() + 5, 18, 18)
            painter.setBrush(QBrush(QColor(*self._hover_rgb)))
            painter.setPen(QPen(Qt.GlobalColor.white, 1.0))
            painter.drawRoundedRect(swatch, 3, 3)

            hex_code = "#{:02X}{:02X}{:02X}".format(*self._hover_rgb)
            painter.setPen(QColor(235, 238, 245))
            painter.drawText(
                QRectF(swatch.right() + 6, badge.top(), badge.width() - 32, badge.height()),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                hex_code,
            )

    # --- Mouse & Keyboard Events ---

    def _commit_polygon(self) -> None:
        if len(self._poly_points) < 3:
            self._poly_points.clear()
            self.update()
            return
        rot = self._current_rotation()
        src_pts = [
            display_to_source(*self._widget_to_display_norm(p), rot)
            for p in self._poly_points
        ]
        shape = WhiteoutShape(
            kind="polygon",
            points=src_pts,
            color=self._whiteout_color,
        )
        self._poly_points.clear()
        self.whiteout_added.emit(shape)
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.setFocus()
        if self._page_pixmap is None:
            return
        pos = event.position()
        page_rect = self._page_rect_widget()
        self._press_pos = pos if event.button() == Qt.MouseButton.LeftButton else None

        if self._tool in ("select", "text", "signature") and (
            event.button() == Qt.MouseButton.LeftButton
        ):
            if self._press_on_box(pos):
                return
            field = self._field_at(pos) if self._tool == "select" else None
            if field is not None:
                self.clear_text_selection()
                self._use_field(field)
                return
        if self._tool in ("text", "signature"):
            if event.button() == Qt.MouseButton.LeftButton and page_rect.contains(pos):
                self._draw_start = self._draw_end = pos
            return

        if self._tool == "crop":
            if event.button() == Qt.MouseButton.LeftButton:
                hit = self._hit_test_crop(pos)
                if hit is not None and self._crop_rect is not None:
                    self._crop_drag_mode = hit
                    self._crop_drag_origin = pos
                    self._crop_rect_orig = list(self._crop_rect)
                elif page_rect.contains(pos):
                    dx, dy = self._widget_to_display_norm(pos)
                    self._crop_rect = [dx, dy, dx, dy]
                    self._crop_drag_mode = "new"
                    self._crop_drag_origin = pos
                    self._crop_rect_orig = list(self._crop_rect)
                self.update()
            return

        if self._tool == "eyedropper":
            if event.button() == Qt.MouseButton.LeftButton:
                rgb = self._sample_color_at(pos)
                if rgb is not None:
                    self._whiteout_color = rgb
                    self.color_picked.emit(rgb)
            return

        if self._tool == "select":
            if event.button() == Qt.MouseButton.RightButton and self._selected_text:
                menu = QMenu(self)
                menu.addAction(tr("Copia testo"), self.copy_selected_text)
                menu.exec(event.globalPosition().toPoint())
                return
            if event.button() == Qt.MouseButton.LeftButton:
                hit_id = self._hit_test_shape(pos)
                self._selected_id = hit_id
                self.whiteout_selected.emit(hit_id)
                if hit_id is not None:
                    self.clear_text_selection()
                    self._dragging_shape_id = hit_id
                    self._drag_start_widget = pos
                    self._drag_delta_widget = QPointF(0, 0)
                elif page_rect.contains(pos):
                    # Begin vector text selection
                    rot = self._current_rotation()
                    self._selecting_text = True
                    self._text_sel_start_src = display_to_source(
                        *self._widget_to_display_norm(pos), rot
                    )
                    self._text_sel_rects.clear()
                    self._selected_text = ""
                else:
                    self.clear_text_selection()
                self.update()
            return

        if self._tool == "rect":
            if event.button() == Qt.MouseButton.LeftButton and page_rect.contains(pos):
                self._rect_start = pos
                self._rect_current = pos
                self.update()
            return

        if self._tool == "polygon":
            if event.button() == Qt.MouseButton.RightButton:
                if self._poly_points:
                    self._poly_points.pop()
                    self.update()
                return
            if event.button() == Qt.MouseButton.LeftButton and page_rect.contains(pos):
                # Snap-close if clicking near the first vertex with >= 3 points
                if len(self._poly_points) >= 3:
                    p0 = self._poly_points[0]
                    if math.hypot(p0.x() - pos.x(), p0.y() - pos.y()) <= 12.0:
                        self._commit_polygon()
                        return
                self._poly_points.append(pos)
                self.update()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._tool in ("select", "text") and event.button() == Qt.MouseButton.LeftButton:
            if self._box is not None and self._box_hit(event.position()) is not None:
                self._box_drag = None
                self.edit_text_box()
                return
        if self._tool == "polygon" and event.button() == Qt.MouseButton.LeftButton:
            # Remove duplicate point if double-click appended a very close vertex
            if len(self._poly_points) >= 2:
                a, b = self._poly_points[-2], self._poly_points[-1]
                if math.hypot(a.x() - b.x(), a.y() - b.y()) < 3.0:
                    self._poly_points.pop()
            if len(self._poly_points) >= 3:
                self._commit_polygon()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        self._mouse_pos = pos

        if self._tool == "crop":
            r = self._page_rect_widget()
            if self._crop_drag_mode is not None and self._crop_rect is not None and self._crop_rect_orig is not None and r.width() > 0 and r.height() > 0:
                dx, dy = self._widget_to_display_norm(pos)
                ox, oy = self._widget_to_display_norm(self._crop_drag_origin or pos)
                ddx, ddy = dx - ox, dy - oy
                x1, y1, x2, y2 = self._crop_rect_orig
                x1, x2 = min(x1, x2), max(x1, x2)
                y1, y2 = min(y1, y2), max(y1, y2)
                mode = self._crop_drag_mode
                min_s = 0.02

                if mode == "new":
                    self._crop_rect = [ox, oy, dx, dy]
                elif mode == "move":
                    w_n, h_n = x2 - x1, y2 - y1
                    nx1 = max(0.0, min(1.0 - w_n, x1 + ddx))
                    ny1 = max(0.0, min(1.0 - h_n, y1 + ddy))
                    self._crop_rect = [nx1, ny1, nx1 + w_n, ny1 + h_n]
                else:
                    if "l" in mode:
                        x1 = max(0.0, min(x2 - min_s, dx))
                    if "r" in mode:
                        x2 = min(1.0, max(x1 + min_s, dx))
                    if "t" in mode:
                        y1 = max(0.0, min(y2 - min_s, dy))
                    if "b" in mode:
                        y2 = min(1.0, max(y1 + min_s, dy))
                    self._crop_rect = [x1, y1, x2, y2]

                cr_norm = self.crop_rect_norm()
                if cr_norm is not None:
                    self.crop_rect_changed.emit(cr_norm)
                self.update()
            else:
                hit = self._hit_test_crop(pos)
                cursor_map = {
                    "tl": Qt.CursorShape.SizeFDiagCursor,
                    "br": Qt.CursorShape.SizeFDiagCursor,
                    "tr": Qt.CursorShape.SizeBDiagCursor,
                    "bl": Qt.CursorShape.SizeBDiagCursor,
                    "l": Qt.CursorShape.SizeHorCursor,
                    "r": Qt.CursorShape.SizeHorCursor,
                    "t": Qt.CursorShape.SizeVerCursor,
                    "b": Qt.CursorShape.SizeVerCursor,
                    "move": Qt.CursorShape.SizeAllCursor,
                }
                self.setCursor(cursor_map.get(hit or "", Qt.CursorShape.CrossCursor))
            return

        if self._tool == "eyedropper":
            self._hover_rgb = self._sample_color_at(pos)
            self.hover_color_changed.emit(self._hover_rgb)
            self.update()
            return

        if self._box_drag is not None:
            self._drag_box_to(pos)
            return
        if self._draw_start is not None:
            r = self._page_rect_widget()
            self._draw_end = QPointF(
                max(r.left(), min(r.right(), pos.x())), max(r.top(), min(r.bottom(), pos.y()))
            )
            self.update()
            return
        if self._tool in ("select", "text", "signature") and not event.buttons():
            hit = self._box_hit(pos)
            if hit is not None or (self._tool != "signature" and self._text_at(pos) is not None):
                shapes = {
                    "left": Qt.CursorShape.SizeHorCursor,
                    "right": Qt.CursorShape.SizeHorCursor,
                    "top_left": Qt.CursorShape.SizeFDiagCursor,
                    "bottom_right": Qt.CursorShape.SizeFDiagCursor,
                    "top_right": Qt.CursorShape.SizeBDiagCursor,
                    "bottom_left": Qt.CursorShape.SizeBDiagCursor,
                }
                self.setCursor(shapes.get(hit, Qt.CursorShape.SizeAllCursor))
                self.setToolTip("")
                return
            field = self._field_at(pos) if self._tool == "select" else None
            if field is not None:
                self.setCursor(
                    Qt.CursorShape.IBeamCursor
                    if field.kind == "text"
                    else Qt.CursorShape.PointingHandCursor
                )
                self.setToolTip("")
                return
            if self._tool in ("text", "signature"):
                self.setCursor(Qt.CursorShape.CrossCursor)

        if self._tool == "select" and not event.buttons():
            link = self._link_at(pos)
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if link is not None
                else Qt.CursorShape.ArrowCursor
            )
            # Show where it leads before clicking (escaped: tooltips accept HTML)
            tip = link if isinstance(link, str) else ""
            if isinstance(link, int):
                tip = tr("Vai a pagina {page}").format(page=link + 1)
            self.setToolTip(f"<span>{html.escape(tip)}</span>" if tip else "")

        if self._tool == "select" and self._dragging_shape_id is not None and self._drag_start_widget is not None:
            self._drag_delta_widget = pos - self._drag_start_widget
            self.update()
            return

        if (
            self._tool == "select"
            and self._selecting_text
            and self._text_sel_start_src is not None
            and self._model is not None
        ):
            rot = self._current_rotation()
            end_src = display_to_source(*self._widget_to_display_norm(pos), rot)
            txt, rects = self._model.select_text_in_rect(
                self._page_index, self._text_sel_start_src, end_src
            )
            self._selected_text = txt
            self._text_sel_rects = rects
            self.update()
            return

        if self._tool == "rect" and self._rect_start is not None:
            r = self._page_rect_widget()
            clamped = QPointF(
                max(r.left(), min(r.right(), pos.x())),
                max(r.top(), min(r.bottom(), pos.y())),
            )
            self._rect_current = clamped
            self.update()
            return

        if self._tool == "polygon" and self._poly_points:
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._tool == "crop" and self._crop_drag_mode is not None:
            if self._crop_rect is not None:
                x1, y1, x2, y2 = self._crop_rect
                self._crop_rect = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
                if (self._crop_rect[2] - self._crop_rect[0]) < 0.02 or (self._crop_rect[3] - self._crop_rect[1]) < 0.02:
                    self._crop_rect = [0.06, 0.06, 0.94, 0.94]
                self.crop_rect_changed.emit(tuple(self._crop_rect))
            self._crop_drag_mode = None
            self._crop_drag_origin = None
            self._crop_rect_orig = None
            self.update()
            return

        if self._box_drag is not None:
            moved = (event.position() - self._box_drag_start[0]).manhattanLength() >= 4
            if not moved:  # undo the jitter of a plain click
                _, self._box.u, self._box.v, self._box.width, self._box.ratio = (
                    self._box_drag_start
                )
            self._box_drag = self._box_drag_start = None
            self._refresh_box()
            if not moved and self._box_was_selected:
                self.edit_text_box()  # a click on a box already selected starts typing
            return
        if self._draw_start is not None:
            a, b = self._draw_start, self._draw_end
            self._draw_start = self._draw_end = None
            self._start_new_box(a, b)
            return

        if self._tool == "select" and self._selecting_text:
            self._selecting_text = False
            self.update()
            pos = event.position()
            if self._press_pos is not None and (pos - self._press_pos).manhattanLength() < 4:
                link = self._link_at(pos)
                if link is not None:
                    self.clear_text_selection()
                    self.link_activated.emit(link)
            return

        if self._tool == "select" and self._dragging_shape_id is not None:
            delta = self._drag_delta_widget
            shape_id = self._dragging_shape_id
            self._dragging_shape_id = None
            self._drag_start_widget = None
            self._drag_delta_widget = QPointF(0, 0)

            r = self._page_rect_widget()
            if (abs(delta.x()) > 1.5 or abs(delta.y()) > 1.5) and r.width() > 0 and r.height() > 0:
                rot = self._current_rotation()
                u0, v0 = display_to_source(0.5, 0.5, rot)
                u1, v1 = display_to_source(
                    0.5 + delta.x() / r.width(),
                    0.5 + delta.y() / r.height(),
                    rot,
                )
                self.whiteout_moved.emit(shape_id, u1 - u0, v1 - v0)
            self.update()
            return

        if self._tool == "rect" and self._rect_start is not None and self._rect_current is not None:
            r = QRectF(self._rect_start, self._rect_current).normalized()
            self._rect_start = None
            self._rect_current = None
            if r.width() >= 3.0 and r.height() >= 3.0:
                rot = self._current_rotation()
                p1 = display_to_source(*self._widget_to_display_norm(r.topLeft()), rot)
                p2 = display_to_source(*self._widget_to_display_norm(r.bottomRight()), rot)
                shape = WhiteoutShape(
                    kind="rect",
                    points=[p1, p2],
                    color=self._whiteout_color,
                )
                self.whiteout_added.emit(shape)
            self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.matches(QKeySequence.StandardKey.Copy) and self._selected_text:
            self.copy_selected_text()
            return
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.cancel_in_progress()
            self.clear_text_selection()
            self._selected_id = None
            self.commit_text_box()
            self.whiteout_selected.emit(None)
            if self._tool == "text":
                self.text_tool_closed.emit()
            elif self._tool == "signature":
                self.signature_cancelled.emit()
            return
        if self._tool == "crop":
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.crop_apply_requested.emit()
                return
        if self._tool == "polygon":
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._commit_polygon()
                return
            if key == Qt.Key.Key_Backspace and self._poly_points:
                self._poly_points.pop()
                self.update()
                return
        if key == Qt.Key.Key_PageDown:
            self.page_step_requested.emit(1)
            return
        if key == Qt.Key.Key_PageUp:
            self.page_step_requested.emit(-1)
            return
        if self._box is not None:
            if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
                self.delete_text_box()
                return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.edit_text_box()
                return
        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self._selected_id is not None:
            sid = self._selected_id
            self._selected_id = None
            self.whiteout_delete_requested.emit(sid)
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta > 0:
                self.zoom_requested.emit(1.15)
            elif delta < 0:
                self.zoom_requested.emit(1 / 1.15)
            event.accept()
            return
        # Delegate normal wheel scrolling to PageScrollArea so it scrolls the page first,
        # then advances to next/previous page at the edges.
        event.ignore()


class PageScrollArea(QScrollArea):
    """Scroll container that centers the PageCanvas, supports Ctrl+Wheel zoom,
    and flips pages when wheel-scrolling past the top/bottom of a page."""

    page_step_requested = pyqtSignal(int)  # +1 next, -1 prev

    def __init__(self, canvas: PageCanvas, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidget(canvas)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setStyleSheet("QScrollArea { background-color: #2a2c30; border: none; }")
        self._last_page_flip_ts: float = 0.0

    def scroll_to_top(self) -> None:
        vbar = self.verticalScrollBar()
        vbar.setValue(vbar.minimum())

    def scroll_to_bottom(self) -> None:
        vbar = self.verticalScrollBar()
        vbar.setValue(vbar.maximum())

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            canvas = self.widget()
            if isinstance(canvas, PageCanvas):
                if delta > 0:
                    canvas.zoom_requested.emit(1.15)
                elif delta < 0:
                    canvas.zoom_requested.emit(1 / 1.15)
            event.accept()
            return

        delta = event.angleDelta().y()
        if delta == 0:
            super().wheelEvent(event)
            return

        vbar = self.verticalScrollBar()
        at_bottom = (vbar.maximum() <= vbar.minimum()) or (vbar.value() >= vbar.maximum())
        at_top = (vbar.maximum() <= vbar.minimum()) or (vbar.value() <= vbar.minimum())

        now = time.monotonic()
        if delta < 0 and at_bottom:
            if now - self._last_page_flip_ts >= 0.12:
                self._last_page_flip_ts = now
                self.page_step_requested.emit(1)
            event.accept()
            return
        if delta > 0 and at_top:
            if now - self._last_page_flip_ts >= 0.12:
                self._last_page_flip_ts = now
                self.page_step_requested.emit(-1)
            event.accept()
            return

        super().wheelEvent(event)
