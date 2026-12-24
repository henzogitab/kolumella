# SPDX-License-Identifier: GPL-3.0-only
"""Automated verification tests for Kolumella engine and UI."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Keep the tests away from the user's own preferences
_CONFIG_DIR = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG_DIR.name
_CONFIG_FILE = Path(_CONFIG_DIR.name, "Kolumella", "Kolumella.conf")
_CONFIG_FILE.parent.mkdir()
_CONFIG_FILE.write_text("[General]\nlanguage=it\n")  # the checks below read Italian texts

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Poppler", "0.18")
from gi.repository import GLib, Poppler  # noqa: E402
from PIL import Image, ImageChops  # noqa: E402
from pypdf import PdfReader, PdfWriter  # noqa: E402

from pdf_engine import PDFDocumentModel, WhiteoutShape


def _make_sample_pdf(path: Path, pages: list[tuple[str, float, float]]) -> None:
    surface = cairo.PDFSurface(str(path), pages[0][1], pages[0][2])
    ctx = cairo.Context(surface)
    for text, w, h in pages:
        surface.set_size(w, h)
        ctx.set_source_rgb(1, 1, 1)
        ctx.paint()
        ctx.set_source_rgb(0, 0, 0)
        ctx.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(24)
        ctx.move_to(50, 100)
        ctx.show_text(text)
        surface.show_page()
    surface.finish()


def _make_sample_image(path: Path) -> None:
    im = Image.new("RGB", (300, 200), (40, 120, 200))
    im.save(path, format="PNG")


def _render_pdf_page(path: Path, page_idx: int) -> Image.Image:
    doc = Poppler.Document.new_from_bytes(GLib.Bytes.new(path.read_bytes()), None)
    page = doc.get_page(page_idx)
    w, h = page.get_size()
    iw, ih = int(round(w)), int(round(h))
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, iw, ih)
    ctx = cairo.Context(surf)
    ctx.set_source_rgb(1, 1, 1)
    ctx.paint()
    page.render(ctx)
    surf.flush()
    return Image.frombuffer(
        "RGB", (iw, ih), surf.get_data(), "raw", "BGRX", surf.get_stride(), 1
    ).copy()


def test_apply_normalize_and_multi_insert() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        pdf1 = tmp / "doc1.pdf"
        pdf2 = tmp / "extra.pdf"
        img1 = tmp / "pic.png"
        txt1 = tmp / "note.txt"
        md1 = tmp / "readme.md"

        # Page 0: oversized cover (1200x1600), Page 1 & 2: standard A4 (595x842)
        _make_sample_pdf(
            pdf1,
            [
                ("HUGE_COVER", 1200, 1600),
                ("PAGE_TWO_SECRET", 595, 842),
                ("PAGE_THREE_VECTOR", 595, 842),
            ],
        )
        _make_sample_pdf(pdf2, [("EXTRA_PDF", 595, 842)])
        _make_sample_image(img1)
        txt1.write_text("Hello from plain text!", encoding="utf-8")
        md1.write_text("# Heading\n\nSome **markdown** text.", encoding="utf-8")

        model = PDFDocumentModel()
        model.open_pdf(pdf1)
        assert len(model.pages) == 3

        # 1. Normalize oversized cover (page 0) to most common size (595x842)
        mc_w, mc_h = model.most_common_page_size()
        assert abs(mc_w - 595) < 2 and abs(mc_h - 842) < 2
        changed = model.normalize_pages([0], mc_w, mc_h, keep_aspect=True)
        assert changed == 1
        nw, nh = model.get_page_size(0)
        assert abs(nw - 595) < 2 and abs(nh - 842) < 2

        # 2. Apply whiteout directly on page 1 in RASTERIZE mode (maximum security)
        model.add_whiteout(
            1,
            WhiteoutShape(kind="rect", points=[(0.05, 0.05), (0.90, 0.25)], color=(240, 235, 220)),
        )
        assert model.apply_whiteouts_to_page(1, mode="rasterize", raster_dpi=150)
        assert len(model.pages[1].whiteouts) == 0

        # 3. Apply polygon whiteout directly on page 2 in OVERLAY mode (vector)
        model.add_whiteout(
            2,
            WhiteoutShape(
                kind="polygon",
                points=[(0.1, 0.1), (0.9, 0.1), (0.5, 0.4)],
                color=(200, 230, 255),
            ),
        )
        assert model.apply_whiteouts_to_page(2, mode="overlay")
        assert len(model.pages[2].whiteouts) == 0

        # Verify Undo restores the staged whiteout on page 2, and Redo re-applies it
        assert model.undo()
        assert len(model.pages[2].whiteouts) == 1
        assert model.redo()
        assert len(model.pages[2].whiteouts) == 0

        # 4. Multi-file insert (PDF + PNG + TXT + MD) in a single shot at index 1 (after page 1)
        inserted, errors = model.insert_files([pdf2, img1, txt1, md1], insert_at=1, fit_image_a4=True)
        assert not errors, f"Unexpected errors: {errors}"
        assert inserted == 4
        assert len(model.pages) == 7

        # Export & verify both per-page rasterize (now index 5) and per-page overlay (now index 6)
        out_pdf = tmp / "final.pdf"
        model.export_pdf(out_pdf, mode="overlay")
        reader = PdfReader(out_pdf)
        assert len(reader.pages) == 7
        # Page 5 was rasterized -> zero recoverable text!
        assert (reader.pages[5].extract_text() or "").strip() == ""
        # Page 6 was overlay -> vector text still present, polygon visually drawn!
        assert "PAGE_THREE_VECTOR" in (reader.pages[6].extract_text() or "")
        im6 = _render_pdf_page(out_pdf, 6)
        px = im6.getpixel((int(im6.width * 0.5), int(im6.height * 0.2)))
        assert all(abs(px[i] - (200, 230, 255)[i]) <= 3 for i in range(3)), f"Got {px}"

        model.close()
        print("Engine tests (apply, normalize, multi-insert) PASSED!")


def test_gui_new_features() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication
    from main_window import InsertDialog, MainWindow, NormalizePagesDialog

    _app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf1 = Path(tmpdir) / "gui_test.pdf"
        _make_sample_pdf(
            pdf1,
            [("P1", 1000, 1400), ("P2", 595, 842), ("P3", 595, 842)],
        )
        win = MainWindow(initial_file=str(pdf1))
        win.show()
        assert len(win.model.pages) == 3

        # Toggle Grid Mode on and off
        win.act_grid_mode.setChecked(True)
        assert win.right_stack.currentIndex() == 1
        win.act_grid_mode.setChecked(False)
        assert win.right_stack.currentIndex() == 0

        # Toggle Whiteout panel and exercise tools + live color preview
        win.act_whiteout.setChecked(True)
        assert win.whiteout_dock.isVisible()
        win._set_tool("polygon")
        win._set_tool("eyedropper")
        win._on_hover_color_changed((120, 130, 140))
        assert "#78828C" in win.whiteout_panel.lbl_swatch.text()
        win._on_color_picked((250, 245, 240))
        assert win._whiteout_color == (250, 245, 240)

        # InsertDialog position math checks
        dlg_ins = InsertDialog(total_pages=3, current_page=1, parent=win)
        dlg_ins.rb_first.setChecked(True)
        dlg_ins.rb_before.setChecked(True)
        assert dlg_ins.insert_index() == 0
        dlg_ins.rb_after.setChecked(True)
        assert dlg_ins.insert_index() == 1
        dlg_ins.rb_specific.setChecked(True)
        dlg_ins.spin_page.setValue(2)
        dlg_ins.rb_before.setChecked(True)
        assert dlg_ins.insert_index() == 1
        dlg_ins.rb_last.setChecked(True)
        dlg_ins.rb_after.setChecked(True)
        assert dlg_ins.insert_index() == 3

        # NormalizePagesDialog target check
        dlg_norm = NormalizePagesDialog(win.model, current_page=0, parent=win)
        tw, th = dlg_norm.target_size()
        assert abs(tw - 595) < 2 and abs(th - 842) < 2

        win.model.close()
        win.close()
    print("Headless GUI tests (Whiteout panel, Grid view, Insert, Normalize) PASSED!")


def _make_form_pdf(path: Path) -> None:
    """2 pages: a text field each, and one field shown on both pages."""
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DictionaryObject,
        NameObject,
        NumberObject,
        TextStringObject,
    )

    base = path.with_suffix(".base.pdf")
    _make_sample_pdf(base, [("F1", 595, 842), ("F2", 595, 842)])
    w = PdfWriter(clone_from=str(base))
    group = DictionaryObject(
        {
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject("scelta"),
            NameObject("/Kids"): ArrayObject(),
        }
    )
    group_ref = w._add_object(group)
    fields = ArrayObject([group_ref])
    for i, page in enumerate(w.pages):
        annots = ArrayObject()
        for y, extra in (
            (
                600,
                {
                    "/FT": NameObject("/Tx"),
                    "/T": TextStringObject(f"nome{i}"),
                    "/V": TextStringObject(f"valore{i}"),
                },
            ),
            (500, {"/Parent": group_ref}),
        ):
            d = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/Widget"),
                    NameObject("/Rect"): ArrayObject([NumberObject(n) for n in (72, y, 172, y + 20)]),
                }
            )
            d.update({NameObject(k): v for k, v in extra.items()})
            ref = w._add_object(d)
            annots.append(ref)
            (group["/Kids"] if "/Parent" in extra else fields).append(ref)
        page[NameObject("/Annots")] = annots
    w.root_object[NameObject("/AcroForm")] = w._add_object(
        DictionaryObject({NameObject("/Fields"): fields})
    )
    w.write(str(path))


def test_forms_texts_and_tools() -> None:
    import pdf_engine
    from pdf_engine import TextItem

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        src, out = tmp / "form.pdf", tmp / "out.pdf"
        _make_form_pdf(src)
        m = PDFDocumentModel()

        # Forms stay fillable, also after pages are edited separately
        m.open_pdf(src)
        for step in ("untouched", "edited"):
            if step == "edited":
                m.crop_pages([0], (0.0, 0.0, 1.0, 0.95))
                m.normalize_pages([1], 400, 566)
            m.export_pdf(out)
            f = PdfReader(out).get_fields()
            assert {"nome0", "nome1", "scelta"} <= set(f), (step, list(f))
            assert f["nome1"]["/V"] == "valore1" and len(f["scelta"]["/Kids"]) == 2, step

        # Texts: undoable, in the saved text, still editable after applying a whiteout
        m.open_pdf(src)
        m.rotate_page(0, 90)
        m.add_text(0, TextItem(u=0.3, v=0.5, text="Perché no €", size=20, angle=270))
        m.add_whiteout(0, WhiteoutShape(kind="rect", points=[(0.1, 0.1), (0.2, 0.2)]))
        before = m._render_to_pil(0, 1.0, True)
        assert m.apply_whiteouts_to_page(0)
        assert len(m.pages[0].texts) == 1
        after = m._render_to_pil(0, 1.0, True)
        assert before.size == after.size
        diff = ImageChops.difference(before, after).convert("L").histogram()
        assert sum(diff[128:]) < 30  # same picture, apart from edge smoothing
        m.export_pdf(out)
        assert "Perché no €" in (PdfReader(out).pages[0].extract_text() or "")
        m.remove_text(0, m.pages[0].texts[0].id)
        assert not m.pages[0].texts and m.undo() and len(m.pages[0].texts) == 1

        # Page numbers and stamps replace the earlier ones
        for _ in range(2):
            m.add_page_numbers([0, 1], "Pagina {n} di {tot}", "bottom_center", 10)
            m.add_stamp([0, 1], "BOZZA", (200, 0, 0), 0.3, diagonal=True)
        assert m.count_texts("number") == 2 and m.count_texts("stamp") == 2
        m.export_pdf(out)
        assert "Pagina 2 di 2" in (PdfReader(out).pages[1].extract_text() or "")

        # Links and bookmarks follow the pages; extraction, password, metadata
        _make_linked_pdf(src)
        m.open_pdf(src)
        assert [t for _, t in m.page_links(0)] == [1]
        m.move_page(1, 2)
        assert [t for _, t in m.page_links(0)] == [2]
        assert ("Due", 2) in [(title, page) for _, title, page in m.outline_entries()]
        m.export_pdf(out, indices=[1], password="pàss")
        r = PdfReader(out)
        assert r.is_encrypted and not r.decrypt("no") and r.decrypt("pàss")
        assert len(r.pages) == 1 and "CHARLIE" in r.pages[0].extract_text()
        m.request_strip_metadata()
        m.export_pdf(out)
        assert m.dirty and not PdfReader(out).metadata
        m.export_images({0: tmp / "p.png", 1: tmp / "p.jpg"}, 72)
        assert Image.open(tmp / "p.png").size == (595, 842) == Image.open(tmp / "p.jpg").size

        # Old page copies are released, and what is left can still be undone
        limit, pdf_engine.MAX_UNDO_BYTES = pdf_engine.MAX_UNDO_BYTES, 1
        try:
            for _ in range(20):
                m.crop_pages([0], (0.0, 0.0, 0.99, 0.99))
            assert len(m._sources) <= pdf_engine.MIN_UNDO_STEPS + 2
            while m.undo():
                m.render_page_rgb(0, 0.2)
        finally:
            pdf_engine.MAX_UNDO_BYTES = limit
    print("Forms, texts & tools tests PASSED!")


def test_text_box_on_page() -> None:
    """Draw a box, type in it, resize, move, restyle and delete it with real events."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication

    from main_window import MainWindow
    from pdf_engine import _text_layout

    _app = QApplication.instance() or QApplication([])
    left = Qt.MouseButton.LeftButton
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf = Path(tmpdir) / "t.pdf"
        _make_sample_pdf(pdf, [("P1", 595, 842), ("P2", 595, 842)])
        win = MainWindow(initial_file=str(pdf))
        win.show()
        QTest.qWait(50)
        c, model = win.canvas, win.model

        def at(u: float, v: float) -> QPoint:
            r = c._page_rect_widget()
            return QPoint(round(r.x() + u * r.width()), round(r.y() + v * r.height()))

        def drag(a: QPoint, b: QPoint) -> None:
            QTest.mousePress(c, left, pos=a)
            QTest.mouseMove(c, b)
            QTest.mouseRelease(c, left, pos=b)

        # Draw and type: the pointer tool comes back by itself
        win.act_text.trigger()
        drag(at(0.2, 0.3), at(0.5, 0.4))
        assert not win.act_text.isChecked() and c._box_editor is not None
        assert abs(c._box.width - 0.3 * 595) < 3
        QTest.keyClicks(c._box_editor, "Testo lungo che deve andare a capo nel riquadro")
        assert not model.pages[0].texts  # still being typed
        QTest.mouseClick(c, left, pos=at(0.8, 0.9))
        assert c._box is None and len(model.pages[0].texts) == 1
        t = model.pages[0].texts[0]
        assert abs(t.u - 0.2) < 0.01 and abs(t.v - 0.3) < 0.01
        rows = len(_text_layout(t)[0])
        assert rows >= 2

        # Select, widen from the right handle, move
        QTest.mouseClick(c, left, pos=at(0.22, 0.31))
        assert c._box is not None and c._box_editor is None
        h = c._box_handles()["right"].toPoint()
        drag(h, h + QPoint(round(0.3 * c._page_rect_widget().width()), 0))
        drag(at(0.25, 0.31), at(0.35, 0.51))
        c.commit_text_box()
        t = model.pages[0].texts[0]
        assert abs(t.width - 0.6 * 595) < 4 and len(_text_layout(t)[0]) < rows
        assert abs(t.u - 0.3) < 0.01 and abs(t.v - 0.5) < 0.01

        # Double click edits; saving through the menu keeps what is being typed
        QTest.mouseDClick(c, left, pos=at(0.32, 0.51))
        if c._box_editor is None:  # the first press of a real double click selects
            QTest.mouseClick(c, left, pos=at(0.32, 0.51))
            QTest.mouseClick(c, left, pos=at(0.32, 0.51))
        frame, final = c._box_polygon().boundingRect(), c._text_polygon(c._box).boundingRect()
        assert abs(frame.height() - final.height()) < 6, (frame.height(), final.height())
        QTest.keyClicks(c._box_editor, " FINE")
        c._text_bar.spin_size.setValue(20)
        win.act_save.trigger()
        text = " ".join((PdfReader(pdf).pages[0].extract_text() or "").split())
        assert "riquadro FINE" in text, text
        assert model.pages[0].texts[0].size == 20 and not model.dirty

        # Leaving a box empty creates nothing; Canc deletes, undo restores
        win.act_text.trigger()
        QTest.mouseClick(c, left, pos=at(0.1, 0.8))
        QTest.keyClick(c._box_editor, Qt.Key.Key_Escape)
        assert len(model.pages[0].texts) == 1
        QTest.mouseClick(c, left, pos=at(0.32, 0.51))
        QTest.keyClick(c, Qt.Key.Key_Delete)
        assert not model.pages[0].texts
        win.act_undo.trigger()
        assert len(model.pages[0].texts) == 1

        # Changing page while typing keeps the text on its own page
        win.act_text.trigger()
        drag(at(0.1, 0.1), at(0.4, 0.2))
        QTest.keyClicks(c._box_editor, "prima")
        win._jump_to_page(1)
        assert len(model.pages[0].texts) == 2 and not model.pages[1].texts
        model.dirty = False
        win.close()
    print("Text box on page tests PASSED!")


def _make_layers_pdf(path: Path) -> None:
    """A page with a hidden red layer, an attachment, page labels, language and tags."""
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
        TextStringObject,
    )

    base = path.with_suffix(".base.pdf")
    _make_sample_pdf(base, [("L1", 595, 842)])
    w = PdfWriter(clone_from=str(base))
    w.add_attachment("dati.xml", b"<x/>")
    layer = w._add_object(
        DictionaryObject(
            {NameObject("/Type"): NameObject("/OCG"), NameObject("/Name"): TextStringObject("X")}
        )
    )
    w.root_object[NameObject("/OCProperties")] = DictionaryObject(
        {
            NameObject("/OCGs"): ArrayObject([layer]),
            NameObject("/D"): DictionaryObject({NameObject("/OFF"): ArrayObject([layer])}),
        }
    )
    page = w.pages[0]
    page["/Resources"][NameObject("/Properties")] = DictionaryObject({NameObject("/L"): layer})
    s = DecodedStreamObject()
    s.set_data(
        b"q " + page.get_contents().get_data() + b" Q /OC /L BDC q 1 0 0 rg 100 100 300 100 re f Q EMC"
    )
    page[NameObject("/Contents")] = w._add_object(s)
    w.root_object[NameObject("/Lang")] = TextStringObject("it-IT")
    w.root_object[NameObject("/StructTreeRoot")] = DictionaryObject()
    w.root_object[NameObject("/PageLabels")] = DictionaryObject(
        {
            NameObject("/Nums"): ArrayObject(
                [NumberObject(0), DictionaryObject({NameObject("/S"): NameObject("/r")})]
            )
        }
    )
    w.write(str(path))


def test_layers_attachments_and_images() -> None:
    from pdf_engine import TextItem, prepare_image

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        src, out = tmp / "l.pdf", tmp / "out.pdf"
        _make_layers_pdf(src)
        m = PDFDocumentModel()
        m.open_pdf(src)
        assert m.has_tags

        def bake() -> None:
            m.add_whiteout(0, WhiteoutShape(kind="rect", points=[(0, 0), (0.1, 0.1)]))
            m.apply_whiteouts_to_page(0)

        # Hidden layers stay hidden on screen and in the file, whatever is done to the page
        for step in (
            lambda: None,
            bake,
            lambda: m.crop_pages([0], (0.0, 0.0, 1.0, 0.99)),
            lambda: m.normalize_pages([0], 595, 842),
            lambda: m.insert_files([src]),
        ):
            step()
            m.export_pdf(out)
            for im in (m._render_to_pil(0, 1.0, False), _render_pdf_page(out, 0)):
                assert im.getpixel((200, 700))[1] > 200, "livello nascosto visibile"
            r = PdfReader(out)
            assert "dati.xml" in r.attachments and r.root_object["/Lang"] == "it-IT"
            assert r.page_labels[0] == "i"
        m.export_pdf(out, indices=[0])
        assert not PdfReader(out).attachments

        # Images: photo data left out, transparency kept, same look once saved
        exif = Image.Exif()
        exif[0x010F] = "MARCASEGRETA"
        Image.new("RGB", (400, 200), (0, 120, 0)).save(tmp / "f.jpg", exif=exif)
        logo = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        logo.paste((0, 0, 255, 255), (25, 25, 75, 75))
        logo.save(tmp / "l.png")
        photo, _, ratio = prepare_image(tmp / "f.jpg")
        assert b"MARCASEGRETA" not in photo and ratio == 0.5
        sign, _, ratio2 = prepare_image(tmp / "l.png")
        m.open_pdf(src)
        m.add_text(0, TextItem(kind="image", u=0.5, v=0.5, image=photo, width=200, ratio=ratio))
        m.add_text(0, TextItem(kind="image", u=0.5, v=0.5, image=sign, width=100, ratio=ratio2))
        m.export_pdf(out)
        im = _render_pdf_page(out, 0)
        assert im.getpixel((303, 427))[1] > 90 and im.getpixel((303, 427))[2] < 60  # transparent
        assert im.getpixel((347, 470))[2] > 200  # opaque blue
    print("Layers, attachments & images tests PASSED!")


def test_form_filling() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication

    from main_window import MainWindow

    _app = QApplication.instance() or QApplication([])
    left = Qt.MouseButton.LeftButton
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf, out = Path(tmpdir) / "f.pdf", Path(tmpdir) / "o.pdf"
        _make_form_pdf(pdf)
        win = MainWindow(initial_file=str(pdf))
        win.show()
        QTest.qWait(50)
        c, m = win.canvas, win.model

        def values() -> dict:
            m.export_pdf(out)
            return {k: v.get("/V") for k, v in PdfReader(out).get_fields().items()}

        # Click, type, Tab to the next field, save while still typing
        first = c._fields[0]
        QTest.mouseClick(c, left, pos=c._field_polygon(first).boundingRect().center().toPoint())
        assert c._field_editor is not None
        c._field_editor.selectAll()
        QTest.keyClicks(c._field_editor, "Mario Rossi")
        QTest.keyClick(c._field_editor, Qt.Key.Key_Tab)
        assert m.form_fields(0)[0].value == "Mario Rossi" and c._field.name == "scelta"
        QTest.keyClicks(c._field_editor, "secondo")
        win.act_save.trigger()
        saved = {k: v.get("/V") for k, v in PdfReader(pdf).get_fields().items()}
        assert saved["nome0"] == "Mario Rossi" and saved["scelta"] == "secondo", saved
        assert saved["nome1"] == "valore1"

        # The same field on another page follows; undo and redo; values survive a crop
        assert {f.name: f.value for f in m.form_fields(1)}["scelta"] == "secondo"
        win.act_undo.trigger()
        assert not values()["scelta"] and values()["nome0"] == "Mario Rossi"
        win.act_redo.trigger()
        m.crop_pages([0], (0.0, 0.0, 1.0, 0.95))
        assert values()["nome0"] == "Mario Rossi"

        # Esc leaves the field as it was
        win._refresh_thumbnails()
        QTest.mouseClick(
            c, left, pos=c._field_polygon(c._fields[0]).boundingRect().center().toPoint()
        )
        QTest.keyClicks(c._field_editor, "XXX")
        QTest.keyClick(c._field_editor, Qt.Key.Key_Escape)
        assert m.form_fields(0)[0].value == "Mario Rossi"

        # Image on the page: placed, resized from a corner keeping proportions, deleted
        from pdf_engine import prepare_image

        Image.new("RGB", (400, 200), (0, 120, 0)).save(Path(tmpdir) / "i.png")
        c.place_image(*prepare_image(Path(tmpdir) / "i.png"))
        w0 = c._box.width
        h = c._box_handles()["bottom_right"].toPoint()
        QTest.mousePress(c, left, pos=h)
        QTest.mouseMove(c, h + QPoint(-40, -20))
        QTest.mouseRelease(c, left, pos=h + QPoint(-40, -20))
        assert c._box.width < w0
        poly = c._box_polygon().boundingRect()
        assert abs(poly.height() / poly.width() - 0.5) < 0.01
        c.commit_text_box()
        assert len(m.pages[0].texts) == 1 and m.pages[0].texts[0].image
        QTest.mouseClick(c, left, pos=poly.center().toPoint())
        QTest.keyClick(c, Qt.Key.Key_Delete)
        assert not m.pages[0].texts
        m.dirty = False
        win.close()
    print("Form filling & image box tests PASSED!")


def test_start_page_and_memory() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication

    from main_window import MainWindow
    from ui_helpers import adopt_old_settings, save_settings, settings

    _app = QApplication.instance() or QApplication([])
    assert settings().fileName().startswith(_CONFIG_DIR.name)
    save_settings({"recent": ["/tmp/vecchio.pdf"], "lastDir": "/tmp"})  # left by an earlier version
    # Preferences saved under the old name are taken over, then deleted
    from PyQt6.QtCore import QSettings

    save_settings({"geometry": None})
    old = QSettings("LitePDF", "LitePDF")
    old.setValue("geometry", "x")
    old.setValue("recent", ["/tmp/vecchio.pdf"])
    old.sync()
    old_file = Path(old.fileName())
    del old
    adopt_old_settings()
    assert not old_file.exists() and settings().value("geometry") == "x"
    save_settings({"geometry": None})
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf = Path(tmpdir) / "a & b.pdf"
        _make_sample_pdf(pdf, [("P1", 595, 842), ("P2", 595, 842)])

        win = MainWindow()
        win.show()
        assert win.right_stack.currentWidget() is win.start_page
        assert not win.act_whiteout.isEnabled()

        win.resize(800, 600)
        win._load_pdf(pdf)
        QTest.qWait(50)
        assert win.right_stack.currentIndex() == 0 and win.act_whiteout.isEnabled()
        assert win.canvas.width() <= win.scroll_area.viewport().width()  # fitted to width
        assert win.toast.isVisible() and "a & b.pdf" in win.toast.text()

        # Removing every page goes back to the start page; undo returns to the document
        win.model.remove_pages([0, 1])
        win._refresh_thumbnails()
        assert win.right_stack.currentWidget() is win.start_page
        win._undo()
        assert win.right_stack.currentIndex() == 0

        # Size and thumbnails column are remembered, even when closing from grid mode
        win.model.dirty = False
        win.act_toggle_thumbs.setChecked(False)
        win.act_grid_mode.setChecked(True)
        win.close()
        win2 = MainWindow()
        win2.show()
        assert (win2.width(), win2.height()) == (800, 600)
        assert not win2.thumb_dock.isVisible() and not win2.act_toggle_thumbs.isChecked()

        # No document name or folder is ever written to the preferences
        saved = Path(settings().fileName()).read_text()
        assert "recent" not in saved and ".pdf" not in saved
        assert "lastDir" not in saved and tmpdir not in saved
        win2.close()
    print("Start page & memory tests PASSED!")


def test_pades_signing() -> None:
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.sign import signers as ph_signers
    from pyhanko.sign.validation import validate_pdf_signature
    from signing import sign_pdf_with_signer
    from sign_dialog import SignDialog

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Signer")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=30))
            .sign(key, hashes.SHA256())
        )
        key_path = tmp / "key.pem"
        cert_path = tmp / "cert.pem"
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

        signer = ph_signers.SimpleSigner.load(str(key_path), str(cert_path))

        in_pdf = tmp / "unsigned.pdf"
        out_inv = tmp / "signed_invisible.pdf"
        out_vis = tmp / "signed_visible.pdf"
        _make_sample_pdf(in_pdf, [("DOC_TO_SIGN", 595, 842)])

        # Invisible PAdES SHA-256
        sign_pdf_with_signer(in_pdf, out_inv, signer, reason="Test", location="Roma", visible=False)
        with open(out_inv, "rb") as f:
            r = PdfFileReader(f)
            assert len(r.embedded_signatures) == 1
            sig = r.embedded_signatures[0]
            status = validate_pdf_signature(sig)
            assert status.intact and status.valid

        # Visible PAdES SHA-256 on top of already-signed PDF (incremental!)
        sign_pdf_with_signer(
            out_inv, out_vis, signer, reason="Seconda firma", visible=True, visible_page=0
        )
        with open(out_vis, "rb") as f:
            r = PdfFileReader(f)
            assert len(r.embedded_signatures) == 2
            for sig in r.embedded_signatures:
                status = validate_pdf_signature(sig)
                assert status.intact and status.valid

        # Signature box chosen on the page, with an image, also on a rotated page
        import subprocess
        import shutil

        from pdf_engine import prepare_image
        from signing import PKCS11CertInfo, sign_file_asics, sign_file_cades
        from stamp import StampSpec

        Image.new("RGB", (300, 200), (0, 0, 220)).save(tmp / "logo.png")
        logo = prepare_image(tmp / "logo.png")[0]
        for rot in (0, 90, 180, 270):
            w = PdfWriter(clone_from=str(in_pdf))
            w.pages[0].rotate(rot)
            w.write(str(tmp / "rot.pdf"))
            sign_pdf_with_signer(
                tmp / "rot.pdf",
                out_vis,
                signer,
                visible=True,
                visible_page=0,
                visible_rect=(0.5, 0.5, 0.8, 0.7),
                stamp=StampSpec(image=logo),
            )
            im = _render_pdf_page(out_vis, 0)
            inside = im.getpixel((int(im.width * 0.65), int(im.height * 0.6)))
            outside = im.getpixel((int(im.width * 0.45), int(im.height * 0.6)))
            assert inside[2] > 180 and inside[0] < 60 and outside == (255, 255, 255), rot

        # CAdES: a valid envelope that holds the very same file
        envelope = tmp / "unsigned.pdf.p7m"
        sign_file_cades(in_pdf, envelope, signer)
        if shutil.which("openssl"):
            subprocess.run(
                ["openssl", "cms", "-verify", "-inform", "DER", "-in", str(envelope)]
                + ["-CAfile", str(cert_path), "-purpose", "any", "-out", str(tmp / "back.pdf")],
                check=True,
                capture_output=True,
            )
            assert (tmp / "back.pdf").read_bytes() == in_pdf.read_bytes()

        # ASiC-S: type first and uncompressed, then the very same file and its signature
        import zipfile

        box = tmp / "unsigned.asics"
        sign_file_asics(in_pdf, box, signer, "Relazione è.pdf")
        kind = b"application/vnd.etsi.asic-s+zip"
        assert box.read_bytes()[30 : 38 + len(kind)] == b"mimetype" + kind
        with zipfile.ZipFile(box) as z:
            assert z.testzip() is None
            assert z.namelist() == ["mimetype", "Relazione è.pdf", "META-INF/signature.p7s"]
            assert z.read("Relazione è.pdf") == in_pdf.read_bytes()
            (tmp / "signature.p7s").write_bytes(z.read("META-INF/signature.p7s"))
        if shutil.which("openssl"):
            changed = tmp / "changed.pdf"
            changed.write_bytes(in_pdf.read_bytes() + b" ")
            for content, valid in ((in_pdf, True), (changed, False)):
                result = subprocess.run(
                    ["openssl", "cms", "-verify", "-binary", "-inform", "DER"]
                    + ["-in", str(tmp / "signature.p7s"), "-content", str(content)]
                    + ["-CAfile", str(cert_path), "-purpose", "any", "-out", os.devnull],
                    capture_output=True,
                )
                assert (result.returncode == 0) == valid, result.stderr

        # Time stamp: nothing is written if the chosen server does not work
        import asyncio
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from asn1crypto import tsp
        from pyhanko.sign.timestamps import DummyTimeStamper

        from signing import test_tsa

        class Tsa(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                req = tsp.TimeStampReq.load(self.rfile.read(int(self.headers["Content-Length"])))
                dummy = DummyTimeStamper(signer.signing_cert, signer.signing_key)
                body = asyncio.run(dummy.async_request_tsa_response(req)).dump()
                self.send_response(200)
                self.send_header("Content-Type", "application/timestamp-reply")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Tsa)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        good, dead = f"http://127.0.0.1:{server.server_port}/tsa", "http://127.0.0.1:1/tsa"
        assert "Ora certificata" in test_tsa(good)
        sign_pdf_with_signer(in_pdf, out_inv, signer, tsa_url=good)
        with open(out_inv, "rb") as f:
            attrs = PdfFileReader(f).embedded_signatures[0].signer_info["unsigned_attrs"]
            assert "signature_time_stamp_token" in [a["type"].native for a in attrs]
        sign_file_cades(in_pdf, envelope, signer, tsa_url=good)
        sign_file_asics(in_pdf, box, signer, "a.pdf", tsa_url=good)
        never = tmp / "mai.pdf"
        for url, user in ((dead, ""), (good, "utente")):  # no login over http
            try:
                sign_pdf_with_signer(in_pdf, never, signer, tsa_url=url, tsa_user=user)
                raise AssertionError("firma riuscita senza marca temporale")
            except AssertionError:
                raise
            except Exception:
                assert not never.exists()
        server.shutdown()

        # Settings: several images, the default one first; servers; nothing readable by others
        from PyQt6.QtWidgets import QMessageBox

        import settings_dialog
        from settings_dialog import (
            SettingsDialog,
            StampImage,
            load_stamp_images,
            TsaServer,
            TsaServerDialog,
            load_tsa_servers,
            tsa_always,
        )
        from ui_helpers import save_settings

        # Main and backup server of the earlier version become two entries of the list
        save_settings({"tsaUrl1": dead, "tsaUrl2": good, "tsaAlways": "true"})
        assert [s.url for s in load_tsa_servers()] == [dead, good]
        prefs = SettingsDialog()
        prefs._images = [StampImage(f"{i:032x}", n, logo) for i, n in ((1, "Sigla"), (2, "Firma"))]
        prefs._show_images(1)
        prefs.rb_every.setChecked(True)
        prefs.combo_every.setCurrentIndex(prefs.combo_every.findData(f"{2:032x}"))
        prefs._servers.append(TsaServer("Con accesso", "https://tsa.example", True, "enzo"))
        prefs._show_tsa(1)
        prefs._default_tsa()
        prefs.chk_always.setChecked(True)
        prefs._save()
        assert [i.name for i in load_stamp_images()] == ["Sigla", "Firma"]
        assert [s.url for s in load_tsa_servers()] == [good, dead, "https://tsa.example"]
        assert tsa_always() and "tsaUrl1" not in Path(settings_dialog.settings().fileName()).read_text()
        folder = settings_dialog._images_dir()
        assert folder.stat().st_mode & 0o077 == 0
        assert all(p.stat().st_mode & 0o077 == 0 for p in folder.iterdir())
        dlg = SignDialog(total_pages=2, current_page=0)
        assert dlg.combo_image.count() == 7 and dlg.stamp_spec().image == logo
        assert dlg.combo_image.currentText() == "Firma"  # the same for every signature
        dlg.combo_cert.addItem("x", PKCS11CertInfo("X", b"2", "Mario", "CA", "01/01/2030", False))
        assert dlg.combo_tsa.count() == 4 and dlg.build_sign_config().tsa_url == good
        dlg.combo_tsa.setCurrentIndex(3)
        dlg.edit_tsa_pass.setText("segreta")
        cfg = dlg.build_sign_config()
        assert (cfg.tsa_url, cfg.tsa_user, cfg.tsa_password) == (
            "https://tsa.example", "enzo", "segreta"
        )
        dlg.combo_tsa.setCurrentIndex(1)  # the password is only for the server that asks for it
        assert dlg.build_sign_config().tsa_password == "" and not dlg.edit_tsa_pass.text()
        dlg.combo_tsa.setCurrentIndex(0)
        assert dlg.build_sign_config().tsa_url == ""
        dlg.close()
        # A login over plain http is refused; removed images disappear from the disk
        shown: list[str] = []
        real = QMessageBox.warning
        QMessageBox.warning = staticmethod(lambda *a: shown.append(a[2]))
        try:
            edit = TsaServerDialog(TsaServer("X", "http://tsa.example", True, "enzo"))
            edit._confirm()
            assert shown and "https://" in shown[0] and not edit.result()
        finally:
            QMessageBox.warning = real
        # One default for qualified signatures, another one for the others
        prefs = SettingsDialog()
        prefs.rb_by_type.setChecked(True)
        prefs.combo_feq.setCurrentIndex(prefs.combo_feq.findData(f"{1:032x}"))
        prefs.combo_fea.setCurrentIndex(prefs.combo_fea.findData(f"{2:032x}"))
        ids = [prefs.combo_feq.itemData(i) for i in range(prefs.combo_feq.count())]
        assert ids == ["feq_it", "fea_it", "feq_en", "fea_en", f"{1:032x}", f"{2:032x}"]  # exactly the listed images
        assert prefs.list_images.count() == 6
        prefs.list_images.setCurrentRow(0)  # built-in: cannot be deleted
        assert not prefs.btn_remove.isEnabled() and not prefs.btn_rename.isEnabled()
        prefs._save()
        dlg = SignDialog(total_pages=2, current_page=0)
        assert dlg.combo_image.currentText() == "Firma"
        dlg.combo_cert.addItem(
            "x", PKCS11CertInfo("", b"1", "Mario", "CA", "01/01/2030", False, True, False, True, True)
        )
        assert dlg.combo_image.currentText() == "Sigla"
        dlg.close()
        # Deleted images give way to the built-in stamps
        prefs = SettingsDialog()
        for _ in range(2):
            prefs.list_images.setCurrentRow(4)
            assert prefs.btn_remove.isEnabled()
            prefs._remove()
        prefs._servers.clear()
        assert (prefs.combo_feq.currentData(), prefs.combo_fea.currentData()) == ("feq_it", "fea_it")
        prefs._save()
        assert not load_stamp_images() and not list(folder.iterdir()) 
        assert not load_tsa_servers() and not tsa_always()

        # A stamp in the other language can be the default too
        prefs = SettingsDialog()
        prefs.combo_feq.setCurrentIndex(prefs.combo_feq.findData("feq_en"))
        prefs._save()
        assert settings_dialog.load_stamp_defaults().for_signature(True) == "feq_en"
        save_settings({"stampDefaultFeq": None})

        # Built-in stamps: they follow the certificate until an image is picked by hand
        def cert_info(cid: bytes, *flags: bool) -> PKCS11CertInfo:
            return PKCS11CertInfo("", cid, "Mario", "CA", "01/01/2030", False, True, *flags)

        dlg = SignDialog(total_pages=2, current_page=0)
        dlg.grp_visible.setChecked(True)
        assert dlg.combo_image.currentData().id == "fea_it"
        for i, flags in enumerate(
            ((False, True, True), (False, False, False), (False, True, False), (True, True, True))
        ):
            dlg.combo_cert.addItem(str(i), cert_info(bytes([i]), *flags))
        for i, kind in ((0, "feq_it"), (1, "fea_it"), (2, "fea_it"), (3, "fea_it"), (0, "feq_it")):
            dlg.combo_cert.setCurrentIndex(i)
            assert dlg.combo_image.currentData().id == kind
        folder = Path(settings_dialog.__file__).parent / "timbri"
        spec = dlg.stamp_spec()
        assert spec.image == (folder / "feq_it.png").read_bytes()
        assert spec.text.startswith("Firmato digitalmente da:")
        dlg.combo_image.activated.emit(0)  # FEQ chosen by hand: kept
        dlg.combo_cert.setCurrentIndex(1)
        assert dlg.combo_image.currentData().id == "feq_it"
        dlg.combo_image.setCurrentIndex(dlg.combo_image.count() - 1)
        dlg._load_preferences()
        assert dlg.combo_image.currentData() is None
        dlg.close()

        # What a certificate declares about itself (ETSI EN 319 412-5)
        from asn1crypto import x509 as asn1_x509
        from signing import qualified_statements

        one = lambda arc: "30 08 06 06 04 00 8e 46 01 " + arc  # noqa: E731
        kind = lambda k: "30 13 06 06 04 00 8e 46 01 06 30 09 06 07 04 00 8e 46 01 06 " + k  # noqa: E731
        law = "30 0e 06 06 04 00 8e 46 01 07 30 04 13 02 47 42"
        for parts, expected in (
            ([one("01"), one("04"), kind("01")], (True, True)),
            ([one("01"), one("04")], (True, True)),
            ([one("01")], (True, False)),
            ([one("04")], (False, False)),
            ([one("01"), one("04"), kind("02")], (False, False)),  # seal
            ([one("01"), one("04"), law], (False, False)),  # United Kingdom
            (["ff ff"], (False, False)),
            (None, (False, False)),
        ):
            builder = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(subject)
                .public_key(key.public_key())
                .serial_number(1)
                .not_valid_before(now)
                .not_valid_after(now + datetime.timedelta(days=1))
            )
            if parts is not None:
                body = bytes.fromhex("".join(parts))
                builder = builder.add_extension(
                    x509.UnrecognizedExtension(
                        x509.ObjectIdentifier("1.3.6.1.5.5.7.1.3"), bytes([0x30, len(body)]) + body
                    ),
                    critical=False,
                )
            der = builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)
            assert qualified_statements(asn1_x509.Certificate.load(der)) == expected, parts

        # Headless SignDialog check
        dlg = SignDialog(total_pages=2, current_page=0)
        assert "libbit4xpki.so" in dlg._current_lib_path()
        assert dlg.btn_aruba.isEnabled()
        dlg.show()
        # The second PIN is asked for in plain sight, and only for the right certificate
        dlg.combo_cert.addItem(
            "Firma", PKCS11CertInfo("DS0", b"1", "Mario", "CA", "01/01/2030", True, True)
        )
        dlg.combo_cert.addItem("Altro", PKCS11CertInfo("X", b"2", "Mario", "CA", "01/01/2030", False))
        assert dlg.box_sign_pin.isVisible() and "Serve anche" in dlg.lbl_pin_hint.text()
        dlg.combo_cert.setCurrentIndex(1)
        assert "Serve anche" not in dlg.lbl_pin_hint.text()
        dlg.grp_visible.setChecked(True)
        dlg.set_custom_box((1, (0.1, 0.1, 0.4, 0.2)))
        cfg = dlg.build_sign_config()
        assert cfg.visible and cfg.visible_page == 1 and cfg.visible_rect == (0.1, 0.1, 0.4, 0.2)
        dlg.rb_cades.setChecked(True)
        cfg = dlg.build_sign_config()
        assert cfg.format == "cades" and not cfg.visible
        dlg.rb_asics.setChecked(True)
        cfg = dlg.build_sign_config()
        assert cfg.format == "asics" and not cfg.visible
        dlg.rb_pades.setChecked(True)
        cfg = dlg.build_sign_config()
        assert cfg.format == "pades" and cfg.visible
        dlg.close()

    print("PAdES signing & SignDialog tests PASSED!")


def _make_linked_pdf(path: Path) -> None:
    """3 pages with title, bookmarks, and a link from page 0 to page 1."""
    from pypdf import PdfWriter
    from pypdf.annotations import Link
    from pypdf.generic import Fit

    base = path.with_suffix(".base.pdf")
    _make_sample_pdf(base, [("ALPHA", 595, 842), ("BRAVO", 595, 842), ("CHARLIE", 595, 842)])
    w = PdfWriter(clone_from=str(base))
    w.add_annotation(0, Link(rect=(50, 50, 200, 200), target_page_index=1, fit=Fit("/Fit")))
    # Explicit page reference: the form that can drag a deleted page into the file
    from pypdf.generic import ArrayObject, NameObject

    link = w.pages[0]["/Annots"][0].get_object()
    link.pop("/A", None)
    link[NameObject("/Dest")] = ArrayObject([w.pages[1].indirect_reference, NameObject("/Fit")])
    top = w.add_outline_item("Uno", 0)
    w.add_outline_item("Due", 1, parent=top)
    w.add_outline_item("Tre", 2)
    w.add_metadata({"/Title": "Titolo di prova"})
    w.write(str(path))


def test_safe_export() -> None:
    from pypdf import PdfWriter

    from pdf_engine import MAX_SCREEN_PIXELS, PasswordRequiredError, compress_pdf_file

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        src, out = tmp / "src.pdf", tmp / "out.pdf"
        _make_linked_pdf(src)

        # Exporting a temporary copy must not change the document state
        m = PDFDocumentModel()
        m.open_pdf(src)
        assert m.unmodified_file_bytes() == src.read_bytes()
        m.rotate_page(0, 90)
        m.export_pdf(out)
        assert m.dirty and m.current_path == src and m.unmodified_file_bytes() is None
        m.mark_saved(out)
        assert not m.dirty and m.current_path == out and m.unmodified_file_bytes()

        # Title, bookmarks and internal links survive
        r = PdfReader(out)
        assert r.metadata.title == "Titolo di prova"
        assert r.outline[0].title == "Uno" and r.outline[1][0].title == "Due"
        dest = r.pages[0]["/Annots"][0].get_object()["/Dest"][0]
        assert dest.idnum == r.pages[1].indirect_reference.idnum

        # A deleted page must not remain hidden in the file, even if something links to it
        m.open_pdf(src)
        m.remove_page(1)
        m.export_pdf(out)
        r = PdfReader(out)
        assert len(r.pages) == 2
        assert [e.title for e in r.outline] == ["Uno", "Tre"]
        n_streams = sum(1 for n in range(1, r.trailer["/Size"]) if _is_page_dict(r, n))
        assert n_streams == 2, f"Pagine presenti nel file: {n_streams}"

        # A damaged file leaves the current document open
        bad = tmp / "bad.pdf"
        bad.write_bytes(b"not a pdf")
        try:
            m.open_pdf(bad)
            raise AssertionError("bad.pdf aperto")
        except AssertionError:
            raise
        except Exception:
            assert len(m.pages) == 2

        # Password: missing, wrong, right
        w = PdfWriter(clone_from=str(src))
        w.encrypt("segreta", "owner", algorithm="AES-256")
        enc = tmp / "enc.pdf"
        w.write(str(enc))
        for pw in ("", "errata"):
            try:
                m.open_pdf(enc, password=pw)
                raise AssertionError("password non richiesta")
            except PasswordRequiredError:
                pass
        m.open_pdf(enc, password="segreta")
        assert m.was_encrypted and len(m.pages) == 3 and m.search_text("BRAVO")

        # Huge page: capped on screen, and a rasterized page keeps its physical size
        w = PdfWriter()
        w.add_blank_page(14400, 14400)
        w.write(str(tmp / "huge.pdf"))
        m.open_pdf(tmp / "huge.pdf")
        _, pw_, ph_, _ = m.render_page_rgb(0, scale=1.5)
        assert pw_ * ph_ <= MAX_SCREEN_PIXELS * 1.01

        # Compression also works without Ghostscript
        import pdf_engine

        real_which = pdf_engine.shutil.which
        pdf_engine.shutil.which = lambda _name: None
        try:
            compress_pdf_file(src, out)
        finally:
            pdf_engine.shutil.which = real_which
        assert len(PdfReader(out).pages) == 3
    print("Safe export tests PASSED!")


def test_vector_view() -> None:
    """Images disappear, vectors stay, and the invisible OCR text becomes readable."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    def dark(im: Image.Image, box: tuple[int, int, int, int]) -> bool:
        return im.convert("L").crop(box).getextrema()[0] < 100

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        Image.new("RGB", (595, 842), (200, 30, 30)).save(tmp / "scan.pdf", resolution=72.0)
        w = PdfWriter(clone_from=str(tmp / "scan.pdf"))
        page = w.pages[0]
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
        extra = DecodedStreamObject()
        extra.set_data(
            page.get_contents().get_data()
            + b"\nq BT /F1 24 Tf 3 Tr 72 700 Td (OCRNASCOSTO) Tj ET Q"
            + b"\nq BT /F1 24 Tf 72 500 Td (VISIBILE) Tj ET Q"
            + b"\nq 0 0 0 rg 72 300 100 20 re f Q"
        )
        page[NameObject("/Contents")] = w._add_object(extra)
        w.write(str(tmp / "ocr.pdf"))

        m = PDFDocumentModel()
        m.open_pdf(tmp / "ocr.pdf")
        im = m._render_to_pil(0, 1.0, False, vector_only=True)
        assert im.getpixel((400, 50)) == (255, 255, 255)  # scan hidden
        assert dark(im, (72, 118, 250, 148))  # OCR text drawn
        assert dark(im, (72, 318, 200, 348))  # normal text
        assert dark(im, (80, 525, 160, 540))  # vector shape
        words = m._get_vector_view(m.pages[0]).ocr_words
        assert [x[0] for x in words] == ["OCRNASCOSTO"]
        assert m._render_to_pil(0, 1.0, False).getpixel((400, 50))[0] > 150  # normal view intact
        assert not m.dirty

        # Reading direction is kept on pages stored with a rotation
        for rot in (90, 180, 270):
            w2 = PdfWriter(clone_from=str(tmp / "ocr.pdf"))
            w2.pages[0].rotate(rot)
            w2.write(str(tmp / "rot.pdf"))
            m.open_pdf(tmp / "rot.pdf")
            assert m._get_vector_view(m.pages[0]).ocr_words[0][5] == rot

        m.open_pdf(tmp / "scan.pdf")
        im = m._render_to_pil(0, 1.0, False, vector_only=True)
        assert im.convert("L").getextrema() == (255, 255)
    print("Vector view tests PASSED!")


def _is_page_dict(reader: PdfReader, num: int) -> bool:
    from pypdf.generic import IndirectObject

    try:
        obj = reader.get_object(IndirectObject(num, 0, reader))
    except Exception:
        return False
    return isinstance(obj, dict) and obj.get("/Type") == "/Page"


def test_languages() -> None:
    import ast
    import string
    import subprocess
    import sys

    from strings_en import STRINGS

    folder = Path(__file__).resolve().parent
    names = lambda text: {n for _, n, _, _ in string.Formatter().parse(text) if n}  # noqa: E731
    for it, en in STRINGS.items():
        assert names(it) == names(en), it
        assert en and it.endswith("\n") == en.endswith("\n"), it

    # Every text of the program has its translation, and no translation is left over
    used = set()
    for path in folder.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and isinstance(node.args[0], ast.Constant)
            ):
                used.add(":".join(a.value for a in reversed(node.args)))
    assert used == set(STRINGS), used ^ set(STRINGS)

    # The language is read at start: try each one in a program of its own
    code = """
from PyQt6.QtWidgets import QApplication
app = QApplication([])
from i18n import install_qt_translation
install_qt_translation(app)
from main_window import MainWindow
from settings_dialog import builtin_stamps, load_stamp_defaults
from stamp import stamp_text
w = MainWindow()
from main_window import QMessageBox, VERSION
shown = []
QMessageBox.information = staticmethod(lambda *a: shown.append(a[2]))
w._show_about()
assert shown[0].startswith(f"Kolumella {VERSION} ")
print(w.act_undo.text(), stamp_text("X", None).split()[0], len(builtin_stamps()), load_stamp_defaults().feq, sep="|")
"""
    for lang, saved, expected in (
        ("it_IT.UTF-8", "", "Annulla|Firmato|4|feq_it"),
        ("en_US.UTF-8", "", "Undo|Digitally|4|feq_en"),
        ("de_DE.UTF-8", "", "Undo|Digitally|4|feq_en"),
        ("en_US.UTF-8", "it", "Annulla|Firmato|4|feq_it"),
        ("it_IT.UTF-8", "en", "Undo|Digitally|4|feq_en"),
    ):
        with tempfile.TemporaryDirectory() as config:
            conf = Path(config, "Kolumella", "Kolumella.conf")
            conf.parent.mkdir()
            conf.write_text(f"[General]\nlanguage={saved}\n")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}
            env |= {"LANG": lang, "XDG_CONFIG_HOME": config, "QT_QPA_PLATFORM": "offscreen"}
            run = subprocess.run(
                [sys.executable, "-c", code], cwd=folder, env=env, capture_output=True, text=True
            )
        assert run.stdout.strip() == expected, (lang, saved, run.stdout, run.stderr[-800:])
    print("Italian and English tests PASSED!")


if __name__ == "__main__":
    test_apply_normalize_and_multi_insert()
    test_safe_export()
    test_vector_view()
    test_forms_texts_and_tools()
    test_text_box_on_page()
    test_layers_attachments_and_images()
    test_form_filling()
    test_gui_new_features()
    test_start_page_and_memory()
    test_pades_signing()
    test_languages()
