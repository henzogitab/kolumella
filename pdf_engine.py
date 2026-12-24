# SPDX-License-Identifier: GPL-3.0-only
"""Core PDF document model, rendering, normalization, conversion, and export engine."""

from __future__ import annotations

import copy
import hashlib
import io
import math
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal

import cairo
import gi

gi.require_version("Poppler", "0.18")
from gi.repository import GLib, Poppler  # noqa: E402
from PIL import Image, ImageOps  # noqa: E402
from pypdf import PageObject, PdfReader, PdfWriter, Transformation  # noqa: E402
from pypdf.generic import (  # noqa: E402
    ArrayObject,
    ContentStream,
    DictionaryObject,
    NameObject,
    NumberObject,
    RectangleObject,
    StreamObject,
    TextStringObject,
)

from file_utils import atomic_write_bytes  # noqa: E402
from i18n import tr  # noqa: E402


WhiteoutKind = Literal["rect", "polygon"]
ExportMode = Literal["overlay", "rasterize_modified", "rasterize_all"]
ApplyMode = Literal["overlay", "rasterize"]

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
OFFICE_EXTS = {".docx", ".doc", ".odt", ".rtf", ".xlsx", ".xls", ".ods", ".pptx", ".ppt", ".odp"}
TEXT_EXTS = {".txt", ".md", ".markdown", ".html", ".htm"}

# Upper bounds on rendered pixels, so a tiny PDF with a huge page cannot exhaust the RAM.
MAX_SCREEN_PIXELS = 40_000_000
MAX_EXPORT_PIXELS = 150_000_000  # enough for A0 at 300 DPI
MAX_SURFACE_SIDE = 32_000  # cairo limit is 32767

# Undo steps are dropped (oldest first) when the page copies they hold exceed this size
MAX_UNDO_BYTES = 200_000_000
MIN_UNDO_STEPS = 5


class PasswordRequiredError(ValueError):
    """The PDF needs an opening password (missing or wrong)."""


@dataclass
class WhiteoutShape:
    """A vector whiteout shape stored in normalized [0..1] coordinates of the
    source page in its original displayed orientation (rotation_delta=0)."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    kind: WhiteoutKind = "rect"
    points: list[tuple[float, float]] = field(default_factory=list)
    color: tuple[int, int, int] = (255, 255, 255)  # RGB 0..255

    def normalized_rect(self) -> tuple[float, float, float, float]:
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        return min(xs), min(ys), max(xs), max(ys)

    def rgb_float(self) -> tuple[float, float, float]:
        return (self.color[0] / 255.0, self.color[1] / 255.0, self.color[2] / 255.0)


@dataclass
class TextItem:
    """Text added on a page: free text, page number or stamp.

    The anchor is normalized [0..1] on the source page as displayed with rotation_delta=0,
    like whiteouts. `angle` is clockwise, in degrees, in that same orientation."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    kind: str = "text"  # "text" | "number" | "stamp"
    u: float = 0.0
    v: float = 0.0
    text: str = ""
    size: float = 12.0  # points
    family: str = "Sans"
    bold: bool = False
    color: tuple[int, int, int] = (0, 0, 0)
    opacity: float = 1.0
    angle: float = 0.0
    align: str = "left"  # "left" | "center" | "right" of the anchor
    middle: bool = False  # anchor at the vertical center instead of the top
    width: float = 0.0  # points; above 0 the text wraps inside a box of this width
    image: bytes = b""  # PNG or JPEG: an image `width` wide instead of a text
    ratio: float = 1.0  # height / width of the image

    @property
    def is_empty(self) -> bool:
        return not self.image and not self.text.strip()


def _set_text_font(ctx: cairo.Context, t: TextItem) -> None:
    # Unhinted metrics: lines break at the same word on screen and in the saved file
    options = cairo.FontOptions()
    options.set_hint_style(cairo.HINT_STYLE_NONE)
    options.set_hint_metrics(cairo.HINT_METRICS_OFF)
    ctx.set_font_options(options)
    ctx.select_font_face(
        t.family,
        cairo.FONT_SLANT_NORMAL,
        cairo.FONT_WEIGHT_BOLD if t.bold else cairo.FONT_WEIGHT_NORMAL,
    )
    ctx.set_font_size(t.size)


def _wrap_row(row: str, room: float, measure) -> list[str]:
    """Split one row at word boundaries (inside a word only if it does not fit alone)."""
    out, line = [], ""
    for token in re.findall(r"\s+|\S+", row):
        if token.isspace() or measure((line + token).rstrip()) <= room:
            line += token
            continue
        if line.strip():
            out.append(line.rstrip())
            line = ""
        for ch in token:
            if line and measure(line + ch) > room:
                out.append(line)
                line = ""
            line += ch
    out.append(line.rstrip())
    return out


def _text_layout(t: TextItem) -> tuple[list, tuple[float, float, float, float]]:
    """Lines as (text, x, baseline_y) and the bounding box, in points from the anchor."""
    ctx = cairo.Context(cairo.ImageSurface(cairo.FORMAT_A8, 1, 1))
    _set_text_font(ctx, t)

    def measure(text: str) -> float:
        return ctx.text_extents(text).x_advance

    ascent, descent = ctx.font_extents()[:2]
    step = ascent + descent
    rows = t.text.replace("\t", "    ").split("\n")
    if t.width > 0:
        rows = [part for row in rows for part in _wrap_row(row, t.width + 0.01, measure)]
    widths = [measure(r) for r in rows]
    height = step * len(rows)
    top = -height / 2.0 if t.middle else 0.0
    shift = {"center": 0.5, "right": 1.0}.get(t.align, 0.0)
    lines = [
        (row, -w * shift, top + ascent + i * step) for i, (row, w) in enumerate(zip(rows, widths))
    ]
    width = t.width if t.width > 0 else max(widths, default=0.0)
    return lines, (-width * shift, top, width * (1.0 - shift), top + height)


def text_box(t: TextItem) -> tuple[float, float, float, float]:
    """Bounding box (x0, y0, x1, y1) of the text, in points from its anchor, before rotation."""
    if t.image:
        return (0.0, 0.0, t.width, t.width * t.ratio)
    return _text_layout(t)[1]


def prepare_image(path: str | Path) -> tuple[bytes, float, float]:
    """Load an image to place on a page: (data, width in points, height / width).
    It is re-encoded, so hidden photo data such as the GPS position is left out."""
    with Image.open(path) as src:
        dpi = src.info.get("dpi", (0, 0))[0]
        im = ImageOps.exif_transpose(src)
        has_alpha = "A" in im.getbands() or "transparency" in im.info
        photo = src.format == "JPEG"
        im = im.convert("RGBA" if has_alpha else "RGB")
        size = im.size
        im.thumbnail((3000, 3000), Image.Resampling.LANCZOS)
        clean = Image.new(im.mode, im.size)
        clean.paste(im)
    buf = io.BytesIO()
    if photo and not has_alpha:
        clean.save(buf, format="JPEG", quality=92)
    else:
        clean.save(buf, format="PNG")
    try:
        dpi = float(dpi)
    except (TypeError, ValueError, ZeroDivisionError):
        dpi = 0.0
    if not 50 <= dpi <= 2400:
        dpi = 96.0
    return buf.getvalue(), size[0] * 72.0 / dpi, size[1] / size[0]


@lru_cache(maxsize=8)
def _image_surface(data: bytes) -> cairo.ImageSurface:
    with Image.open(io.BytesIO(data)) as src:
        jpeg = src.format == "JPEG"
        im = src.convert("RGBA").convert("RGBa")  # cairo wants premultiplied colors
    pixels = bytearray(im.tobytes("raw", "BGRa"))
    surface = cairo.ImageSurface.create_for_data(
        pixels, cairo.FORMAT_ARGB32, im.width, im.height, im.width * 4
    )
    if jpeg:  # stored as JPEG in the PDF too, instead of growing
        surface.set_mime_data(cairo.MIME_TYPE_JPEG, data)
    return surface


@dataclass
class PageItem:
    """Represents a single page in the editable document."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    source_doc_id: str = ""
    source_page_index: int = 0
    rotation_delta: int = 0  # 0, 90, 180, 270 (clockwise)
    whiteouts: list[WhiteoutShape] = field(default_factory=list)
    texts: list[TextItem] = field(default_factory=list)


@dataclass
class SearchMatch:
    """A single text search occurrence on a PDF page (top-down normalized source coords)."""

    page_index: int
    rect_norm: tuple[float, float, float, float]  # (u1, v1, u2, v2)
    snippet: str = ""


@dataclass
class FormField:
    """A fillable field of a page. `rect` is normalized on the source page, top-down."""

    id: int
    kind: str  # "text" | "check" | "radio" | "choice"
    name: str
    rect: tuple[float, float, float, float]
    value: object = ""  # str, or bool for check/radio
    multiline: bool = False
    password: bool = False
    max_len: int = 0
    items: list[str] = field(default_factory=list)


@dataclass
class _State:
    """What one undo step restores."""

    pages: list[PageItem]
    forms: dict[str, dict[int, object]]  # document id -> {field id: value}


@dataclass
class _SourceDoc:
    pdf_bytes: bytes
    poppler_doc: Poppler.Document
    reader: PdfReader
    was_encrypted: bool = False
    has_signatures: bool = False
    has_tags: bool = False  # structure for screen readers
    field_ids: dict[str, list[int]] | None = None
    filled: tuple | None = None  # (form values, reader of the filled-in document)


def _has_tags(reader: PdfReader) -> bool:
    try:
        return reader.root_object.get("/StructTreeRoot") is not None
    except Exception:
        return False


@dataclass
class _VectorView:
    """A page without its images, plus the invisible (OCR) words to draw on top."""

    poppler_doc: Poppler.Document
    # (text, x1, y1, x2, y2, angle) in points, top-down, as displayed before rotation_delta
    ocr_words: list[tuple[str, float, float, float, float, int]]


_INLINE_IMAGE_RE = re.compile(rb"\bBI\b.*?\bID\b", re.S)
_INVISIBLE_TEXT_RE = re.compile(rb"\b[37]\s+Tr\b")
_INVISIBLE_MODES = (3, 7)


def _drop_inline_images(operations: list) -> list:
    return [op for op in operations if op[1] != b"INLINE IMAGE"]


def _keep_invisible_text(operations: list) -> list:
    """Drop the text that is already visible, leaving only the OCR layer."""
    out = []
    mode, stack = 0, []
    for operands, operator in operations:
        if operator == b"q":
            stack.append(mode)
        elif operator == b"Q":
            mode = stack.pop() if stack else 0
        elif operator == b"Tr" and operands:
            mode = int(operands[0])
        elif operator in (b"Tj", b"TJ") and mode not in _INVISIBLE_MODES:
            continue
        elif operator in (b"'", b'"') and mode not in _INVISIBLE_MODES:
            out.append(([], b"T*"))
            continue
        out.append((operands, operator))
    return out


def _filter_content(writer: PdfWriter, page: PageObject, needle: re.Pattern | None, func) -> None:
    """Rewrite the page content and every form with `func`, when `needle` is found (or None)."""
    contents = page.get_contents()
    if contents is not None:
        data = contents.get_data()
        if needle is None or needle.search(data):
            stream = ContentStream(contents, writer)
            stream.operations = func(stream.operations)
            page[NameObject("/Contents")] = writer._add_object(stream)
    for obj in list(writer._objects):
        if isinstance(obj, StreamObject) and obj.get("/Subtype") == "/Form":
            data = obj.get_data()
            if data and (needle is None or needle.search(data)):
                stream = ContentStream(obj, writer)
                stream.operations = func(stream.operations)
                new_data = stream.get_data()
                for key in ("/Filter", "/DecodeParms"):
                    obj.pop(key, None)
                obj._data = new_data
                if hasattr(obj, "decoded_self"):
                    obj.decoded_self = None


def _writer_to_poppler(writer: PdfWriter) -> Poppler.Document:
    buf = io.BytesIO()
    writer.write(buf)
    return Poppler.Document.new_from_bytes(GLib.Bytes.new(buf.getvalue()), None)


def _layout_words(page: Poppler.Page) -> list[tuple[str, float, float, float, float, int]]:
    """Group the page characters into words: (text, x1, y1, x2, y2, clockwise angle)."""
    text = page.get_text() or ""
    ok, rects = page.get_text_layout()
    if not text or not ok:
        return []
    groups: list[list] = [[]]
    for ch, r in zip(text, rects):
        if ch.isspace():
            groups.append([])
        else:
            groups[-1].append(
                (ch, min(r.x1, r.x2), min(r.y1, r.y2), max(r.x1, r.x2), max(r.y1, r.y2))
            )
    groups = [g for g in groups if g]

    # The reading direction comes from the position of the first and last character
    angles: list[int | None] = []
    for g in groups:
        dx = (g[-1][1] + g[-1][3] - g[0][1] - g[0][3]) / 2.0
        dy = (g[-1][2] + g[-1][4] - g[0][2] - g[0][4]) / 2.0
        if len(g) < 2 or (dx == 0 and dy == 0):
            angles.append(None)
        elif abs(dx) >= abs(dy):
            angles.append(0 if dx > 0 else 180)
        else:
            angles.append(90 if dy > 0 else 270)
    # Single characters have no direction of their own: use the most common one
    known = Counter(a for a in angles if a is not None).most_common(1)
    default = known[0][0] if known else 0
    return [
        (
            "".join(c[0] for c in g),
            min(c[1] for c in g),
            min(c[2] for c in g),
            max(c[3] for c in g),
            max(c[4] for c in g),
            default if a is None else a,
        )
        for g, a in zip(groups, angles)
    ]


def _has_signatures(reader: PdfReader) -> bool:
    """True if the PDF contains at least one filled-in signature field."""
    try:
        form = reader.root_object.get("/AcroForm")
        stack = list(form.get_object().get("/Fields") or []) if form else []
        seen = 0
        while stack and seen < 20_000:
            seen += 1
            fld = stack.pop().get_object()
            if fld.get("/FT") == "/Sig" and fld.get("/V") is not None:
                return True
            stack.extend(fld.get("/Kids") or [])
    except Exception:
        return False
    return False


def _parse_pdf(data: bytes, password: str = "") -> _SourceDoc:
    """Parse PDF bytes. Encrypted files are decrypted in memory; the password is not kept."""
    reader = PdfReader(io.BytesIO(data))
    encrypted = reader.is_encrypted
    signed = False
    if encrypted:
        if not reader.decrypt(password):
            raise PasswordRequiredError(tr("Il PDF è protetto da password."))
        signed = _has_signatures(reader)
        buf = io.BytesIO()
        PdfWriter(clone_from=reader).write(buf)
        data = buf.getvalue()
        reader = PdfReader(io.BytesIO(data))
    else:
        signed = _has_signatures(reader)
    if len(reader.pages) == 0:
        raise ValueError(tr("Il PDF non contiene pagine."))
    return _SourceDoc(
        pdf_bytes=data,
        poppler_doc=Poppler.Document.new_from_bytes(GLib.Bytes.new(data), None),
        reader=reader,
        was_encrypted=encrypted,
        has_signatures=signed,
        has_tags=_has_tags(reader),
    )


def source_to_display(u: float, v: float, rotation_delta: int) -> tuple[float, float]:
    """Transform normalized coordinates from source orientation to displayed orientation."""
    rot = rotation_delta % 360
    if rot == 0:
        return u, v
    if rot == 90:
        return 1.0 - v, u
    if rot == 180:
        return 1.0 - u, 1.0 - v
    if rot == 270:
        return v, 1.0 - u
    return u, v


def display_to_source(dx: float, dy: float, rotation_delta: int) -> tuple[float, float]:
    """Transform normalized coordinates from displayed orientation back to source orientation."""
    rot = rotation_delta % 360
    if rot == 0:
        return dx, dy
    if rot == 90:
        return dy, 1.0 - dx
    if rot == 180:
        return 1.0 - dx, 1.0 - dy
    if rot == 270:
        return 1.0 - dy, dx
    return dx, dy


def convert_file_to_pdf_bytes(path: Path, fit_image_a4: bool = False) -> bytes:
    """Convert a supported file (PDF, image, Office doc, Markdown, HTML, TXT) to PDF bytes."""
    suf = path.suffix.lower()
    if suf == ".pdf":
        return path.read_bytes()

    if suf in IMAGE_EXTS:
        return _image_to_pdf_bytes(path, fit_a4=fit_image_a4)

    if suf in OFFICE_EXTS or suf in TEXT_EXTS:
        # 1. Prefer LibreOffice if available for best Office fidelity
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if soffice and suf in OFFICE_EXTS:
            with tempfile.TemporaryDirectory() as tmpdir:
                proc = subprocess.run(
                    [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmpdir, str(path)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                out_pdf = Path(tmpdir) / f"{path.stem}.pdf"
                if proc.returncode == 0 and out_pdf.exists():
                    return out_pdf.read_bytes()

        # 2. Fallback: pandoc -> HTML -> Qt QTextDocument -> PDF (or direct QTextDocument for txt/html/md)
        html_content: str | None = None
        if suf in (".html", ".htm"):
            html_content = path.read_text(encoding="utf-8", errors="replace")
        elif suf in (".txt",):
            text = path.read_text(encoding="utf-8", errors="replace")
            return _html_or_text_to_pdf_bytes(text, is_html=False)
        elif suf in (".md", ".markdown") and not shutil.which("pandoc"):
            text = path.read_text(encoding="utf-8", errors="replace")
            return _html_or_text_to_pdf_bytes(text, is_html=False, is_markdown=True)
        else:
            pandoc = shutil.which("pandoc")
            if pandoc:
                proc = subprocess.run(
                    [pandoc, str(path), "-t", "html", "--standalone"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    html_content = proc.stdout

        if html_content is not None:
            return _html_or_text_to_pdf_bytes(html_content, is_html=True)

        raise RuntimeError(
            tr("Impossibile convertire '{name}' in PDF. "
            "Per documenti Office complessi (.doc/.xlsx/.pptx) installa LibreOffice.").format(name=path.name)
        )

    raise ValueError(tr("Formato file non supportato: {suffix}").format(suffix=path.suffix))


def _image_to_pdf_bytes(image_path: Path, fit_a4: bool = False) -> bytes:
    with Image.open(image_path) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode == "RGBA":
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[3])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        img_w, img_h = im.size
        buf = io.BytesIO()
        if fit_a4:
            dpi = 150.0
            if img_w > img_h:
                canvas_w, canvas_h = 1754, 1240
            else:
                canvas_w, canvas_h = 1240, 1754
            margin = 42
            avail_w = canvas_w - 2 * margin
            avail_h = canvas_h - 2 * margin
            scale = min(avail_w / img_w, avail_h / img_h)
            new_w = max(1, int(round(img_w * scale)))
            new_h = max(1, int(round(img_h * scale)))
            resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
            canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
            canvas.paste(resized, ((canvas_w - new_w) // 2, (canvas_h - new_h) // 2))
            canvas.save(buf, format="PDF", resolution=dpi, quality=92)
        else:
            max_pt = 1200.0
            dpi = max(72.0, max(img_w, img_h) * 72.0 / max_pt)
            im.save(buf, format="PDF", resolution=dpi, quality=92)
        return buf.getvalue()


def _html_or_text_to_pdf_bytes(
    content: str, is_html: bool = True, is_markdown: bool = False
) -> bytes:
    """Render HTML, Markdown, or plain text to an A4 PDF using Qt's native PDF writer."""
    from PyQt6.QtCore import QMarginsF
    from PyQt6.QtGui import QPageLayout, QPageSize, QPdfWriter, QTextDocument

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        doc = QTextDocument()
        if is_html:
            doc.setHtml(content)
        elif is_markdown:
            doc.setMarkdown(content)
        else:
            doc.setPlainText(content)

        writer = QPdfWriter(str(tmp_path))
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        writer.setPageMargins(QMarginsF(15, 15, 15, 15), QPageLayout.Unit.Millimeter)
        writer.setResolution(150)
        doc.print(writer)
        return tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)


class PDFDocumentModel:
    """Manages source PDFs, page ordering, rotations, normalization, whiteouts, undo/redo, and export."""

    def __init__(self) -> None:
        self._sources: dict[str, _SourceDoc] = {}
        self.pages: list[PageItem] = []
        self.current_path: Path | None = None
        self.dirty: bool = False
        self._undo_stack: list[_State] = []
        self._redo_stack: list[_State] = []
        self._forms: dict[str, dict[int, object]] = {}  # values typed in form fields
        self._max_history = 50
        self.strip_metadata: bool = False  # leave title, author, dates out of saved files
        # Opened document: used to carry over its metadata and bookmarks on export
        self._main_doc_id: str | None = None
        self._origin_index: dict[str, int] = {}  # PageItem.id -> page index in that document
        self._vector_views: dict[tuple[str, int], _VectorView] = {}  # small cache
        self._saved_digest: str | None = None  # SHA-256 of current_path as opened/saved

    def close(self) -> None:
        self._main_doc_id = None
        self._origin_index.clear()
        self._vector_views.clear()
        self.strip_metadata = False
        self._saved_digest = None
        self._sources.clear()
        self.pages.clear()
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._forms.clear()
        self.current_path = None
        self.dirty = False

    # --- Undo / Redo ---

    def _push_undo(self, new_sources: set[str] = frozenset()) -> None:
        """Save the current state. `new_sources` are documents already loaded for pages
        that are about to be added."""
        self._undo_stack.append(self._snapshot())
        if len(self._undo_stack) > self._max_history:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self.dirty = True
        self._free_unused_sources(new_sources)

    def _free_unused_sources(self, keep: set[str]) -> None:
        """Release page copies that no undo step can reach any more."""
        current = {p.source_doc_id for p in self.pages} | set(keep)
        if self._main_doc_id:
            current.add(self._main_doc_id)
        while True:
            used = current | {p.source_doc_id for state in self._undo_stack for p in state.pages}
            extra = sum(len(self._sources[i].pdf_bytes) for i in used - current)
            if extra <= MAX_UNDO_BYTES or len(self._undo_stack) <= MIN_UNDO_STEPS:
                break
            self._undo_stack.pop(0)
        for doc_id in [i for i in self._sources if i not in used]:
            del self._sources[doc_id]
            self._forms.pop(doc_id, None)
        for key in [k for k in self._vector_views if k[0] not in used]:
            del self._vector_views[key]

    def _snapshot(self) -> _State:
        return _State(copy.deepcopy(self.pages), copy.deepcopy(self._forms))

    def _restore(self, state: _State) -> None:
        self.pages = state.pages
        changed = {
            d
            for d in {*self._forms, *state.forms}
            if self._forms.get(d, {}) != state.forms.get(d, {})
        }
        self._forms = state.forms
        for doc_id in changed & set(self._sources):
            # Start from the original: a radio group, once set, cannot be cleared
            src = self._sources[doc_id]
            src.poppler_doc = Poppler.Document.new_from_bytes(GLib.Bytes.new(src.pdf_bytes), None)
            for field_id, value in self._forms.get(doc_id, {}).items():
                self._set_poppler_field(src.poppler_doc, field_id, value)
            self._forget_views(doc_id)

    def _forget_views(self, doc_id: str) -> None:
        for key in [k for k in self._vector_views if k[0] == doc_id]:
            del self._vector_views[key]

    # --- Form filling ---

    def form_fields(self, page_index: int) -> list[FormField]:
        """Fields of a page that can be filled in, from top to bottom."""
        if not (0 <= page_index < len(self.pages)):
            return []
        item = self.pages[page_index]
        page = self._sources[item.source_doc_id].poppler_doc.get_page(item.source_page_index)
        w, h = page.get_size()
        if w <= 0 or h <= 0:
            return []
        out = []
        mappings = page.get_form_field_mapping()
        for m in mappings:
            area, f = m.area, m.field
            if f.is_read_only():
                continue
            rect = (area.x1 / w, 1.0 - area.y2 / h, area.x2 / w, 1.0 - area.y1 / h)
            info = FormField(id=f.get_id(), kind="", name=f.get_name() or "", rect=rect)
            kind = f.get_field_type()
            if kind == Poppler.FormFieldType.TEXT:
                text_type = f.text_get_text_type()
                if text_type == Poppler.FormTextType.FILE_SELECT:
                    continue
                info.kind = "text"
                info.value = f.text_get_text() or ""
                info.multiline = text_type == Poppler.FormTextType.MULTILINE
                info.password = f.text_is_password()
                info.max_len = max(0, f.text_get_max_len())
            elif kind == Poppler.FormFieldType.BUTTON:
                button = f.button_get_button_type()
                if button == Poppler.FormButtonType.PUSH:
                    continue
                info.kind = "radio" if button == Poppler.FormButtonType.RADIO else "check"
                info.value = f.button_get_state()
            elif kind == Poppler.FormFieldType.CHOICE:
                info.kind = "choice"
                info.items = [f.choice_get_item(i) or "" for i in range(f.choice_get_n_items())]
                info.value = next(
                    (t for i, t in enumerate(info.items) if f.choice_is_item_selected(i)),
                    f.choice_get_text() or "",
                )
            else:
                continue
            out.append(info)
        out.sort(key=lambda x: (round(x.rect[1], 2), x.rect[0]))
        return out

    @staticmethod
    def _set_poppler_field(doc: Poppler.Document, field_id: int, value: object) -> None:
        f = doc.get_form_field(field_id)
        if f is None:
            return
        kind = f.get_field_type()
        if kind == Poppler.FormFieldType.TEXT:
            f.text_set_text(str(value))
        elif kind == Poppler.FormFieldType.BUTTON:
            f.button_set_state(bool(value))
        elif kind == Poppler.FormFieldType.CHOICE:
            for i in range(f.choice_get_n_items()):
                if f.choice_get_item(i) == value:
                    f.choice_unselect_all()
                    f.choice_select_item(i)
                    break

    def set_form_value(self, page_index: int, target: FormField, value: object) -> bool:
        """Fill in a field (undoable). Returns False if nothing changes."""
        if not (0 <= page_index < len(self.pages)) or value == target.value:
            return False
        if target.kind == "radio" and not value:
            return False
        doc_id = self.pages[page_index].source_doc_id
        self._push_undo()
        values = self._forms.setdefault(doc_id, {})
        if target.kind == "radio":  # one choice per group
            doc = self._sources[doc_id].poppler_doc
            for other in list(values):
                f = doc.get_form_field(other)
                if f is not None and f.get_name() == target.name:
                    del values[other]
        ids = [target.id]
        if target.kind in ("text", "choice"):  # the same field may appear in several places
            ids = self._field_ids(doc_id).get(target.name, ids) if target.name else ids
        for field_id in ids:
            values.pop(field_id, None)
            values[field_id] = value
            self._set_poppler_field(self._sources[doc_id].poppler_doc, field_id, value)
        self._forget_views(doc_id)
        return True

    def _field_ids(self, doc_id: str) -> dict[str, list[int]]:
        """Every place where each named field appears in a source document."""
        src = self._sources[doc_id]
        if src.field_ids is None:
            src.field_ids = {}
            for i in range(src.poppler_doc.get_n_pages()):
                mappings = src.poppler_doc.get_page(i).get_form_field_mapping()
                for m in mappings:
                    f = m.field
                    src.field_ids.setdefault(f.get_name() or "", []).append(f.get_id())
        return src.field_ids

    @staticmethod
    def _lift_field_values(reader: PdfReader) -> None:
        """Poppler writes the value on the box that was filled in: move it to the field it
        belongs to, where other programs look for it."""
        for page in reader.pages:
            for ref in page.get("/Annots") or []:
                node = ref.get_object()
                if node.get("/Subtype") != "/Widget" or "/T" in node:
                    continue
                if not any(k in node for k in ("/V", "/I")):
                    continue
                owner = node
                while "/T" not in owner and "/Parent" in owner:
                    owner = owner["/Parent"].get_object()
                if owner is not node and "/T" in owner:
                    for key in ("/V", "/I"):
                        if key in node:
                            owner[NameObject(key)] = node.raw_get(key)
                            del node[key]

    def _reader(self, doc_id: str) -> PdfReader:
        """Reader of a source document, with the form values typed so far."""
        src = self._sources[doc_id]
        values = self._forms.get(doc_id)
        if not values:
            return src.reader
        if src.filled is None or src.filled[0] != values:
            with tempfile.TemporaryDirectory(prefix="kolumella-") as folder:
                path = Path(folder) / "modulo.pdf"
                src.poppler_doc.save(path.as_uri())
                data = path.read_bytes()
            reader = PdfReader(io.BytesIO(data))
            self._lift_field_values(reader)
            src.filled = (dict(values), reader)
        return src.filled[1]

    @property
    def can_undo(self) -> bool:
        return len(self._undo_stack) > 0

    @property
    def can_redo(self) -> bool:
        return len(self._redo_stack) > 0

    def undo(self) -> bool:
        if not self._undo_stack:
            return False
        self._redo_stack.append(self._snapshot())
        self._restore(self._undo_stack.pop())
        self.dirty = True
        return True

    def redo(self) -> bool:
        if not self._redo_stack:
            return False
        self._undo_stack.append(self._snapshot())
        self._restore(self._redo_stack.pop())
        self.dirty = True
        return True

    # --- Loading & Inserting ---

    def _register_pdf_bytes(self, data: bytes) -> tuple[str, int]:
        src = _parse_pdf(data)
        doc_id = uuid.uuid4().hex[:12]
        self._sources[doc_id] = src
        return doc_id, len(src.reader.pages)

    def open_pdf(self, path: str | Path, password: str = "") -> None:
        path = Path(path)
        data = path.read_bytes()
        # Parse first: if this fails, the document currently open is left untouched
        src = _parse_pdf(data, password)
        num_pages = len(src.reader.pages)
        self.close()
        doc_id = uuid.uuid4().hex[:12]
        self._sources[doc_id] = src
        self.pages = [
            PageItem(source_doc_id=doc_id, source_page_index=i)
            for i in range(num_pages)
        ]
        self._main_doc_id = doc_id
        self._origin_index = {p.id: p.source_page_index for p in self.pages}
        self._saved_digest = hashlib.sha256(data).hexdigest()
        self.current_path = path
        self.dirty = False

    # --- Saved state & what an export would lose ---

    def mark_saved(self, path: str | Path) -> None:
        """Record that the document now lives in `path` (only for real user saves)."""
        self.current_path = Path(path)
        self._saved_digest = hashlib.sha256(self.current_path.read_bytes()).hexdigest()
        self.dirty = False

    def unmodified_file_bytes(self) -> bytes | None:
        """Bytes of the file on disk if it is exactly the document on screen, else None."""
        if self.dirty or self.current_path is None or self._saved_digest is None:
            return None
        try:
            data = self.current_path.read_bytes()
        except OSError:
            return None
        return data if hashlib.sha256(data).hexdigest() == self._saved_digest else None

    def _all_sources(self) -> list[_SourceDoc]:
        ids = {p.source_doc_id for p in self.pages}
        if self._main_doc_id:
            ids.add(self._main_doc_id)
        return [self._sources[i] for i in ids if i in self._sources]

    @property
    def has_signatures(self) -> bool:
        return any(s.has_signatures for s in self._all_sources())

    @property
    def has_tags(self) -> bool:
        return any(s.has_tags for s in self._all_sources())

    @property
    def was_encrypted(self) -> bool:
        return any(s.was_encrypted for s in self._all_sources())

    def insert_files(
        self,
        paths: list[str | Path],
        insert_at: int | None = None,
        fit_image_a4: bool = False,
    ) -> tuple[int, list[str]]:
        """Insert one or more files (PDF, images, Office, text) in a single undoable step.
        Returns (total_pages_inserted, list_of_error_messages)."""
        new_items: list[PageItem] = []
        errors: list[str] = []

        for raw_p in paths:
            p = Path(raw_p)
            try:
                pdf_bytes = convert_file_to_pdf_bytes(p, fit_image_a4=fit_image_a4)
                doc_id, num_pages = self._register_pdf_bytes(pdf_bytes)
                for i in range(num_pages):
                    new_items.append(PageItem(source_doc_id=doc_id, source_page_index=i))
            except Exception as e:
                errors.append(f"{p.name}: {e}")

        if not new_items:
            return 0, errors

        self._push_undo({p.source_doc_id for p in new_items})
        pos = len(self.pages) if insert_at is None else max(0, min(insert_at, len(self.pages)))
        self.pages[pos:pos] = new_items
        return len(new_items), errors

    def insert_pdf(self, path: str | Path, insert_at: int | None = None) -> int:
        count, errors = self.insert_files([path], insert_at=insert_at)
        if errors:
            raise RuntimeError(errors[0])
        return count

    def insert_image_page(
        self,
        image_path: str | Path,
        insert_at: int | None = None,
        fit_a4: bool = False,
    ) -> int:
        pos = len(self.pages) if insert_at is None else max(0, min(insert_at, len(self.pages)))
        count, errors = self.insert_files([image_path], insert_at=pos, fit_image_a4=fit_a4)
        if errors:
            raise RuntimeError(errors[0])
        return pos

    # --- Page Operations ---

    def remove_page(self, index: int) -> None:
        if 0 <= index < len(self.pages):
            self._push_undo()
            self.pages.pop(index)

    def remove_pages(self, indices: list[int]) -> None:
        valid = sorted({i for i in indices if 0 <= i < len(self.pages)}, reverse=True)
        if not valid:
            return
        self._push_undo()
        for i in valid:
            self.pages.pop(i)

    def rotate_page(self, index: int, delta: int) -> None:
        if 0 <= index < len(self.pages):
            self._push_undo()
            self.pages[index].rotation_delta = (self.pages[index].rotation_delta + delta) % 360

    def rotate_pages(self, indices: list[int], delta: int) -> None:
        valid = sorted({i for i in indices if 0 <= i < len(self.pages)})
        if not valid:
            return
        self._push_undo()
        for i in valid:
            self.pages[i].rotation_delta = (self.pages[i].rotation_delta + delta) % 360

    def move_page(self, old_index: int, new_index: int) -> None:
        if (
            0 <= old_index < len(self.pages)
            and 0 <= new_index < len(self.pages)
            and old_index != new_index
        ):
            self._push_undo()
            item = self.pages.pop(old_index)
            self.pages.insert(new_index, item)

    def reorder_pages(self, new_order_ids: list[str]) -> None:
        if len(new_order_ids) != len(self.pages):
            return
        by_id = {p.id: p for p in self.pages}
        if set(new_order_ids) != set(by_id.keys()):
            return
        current_ids = [p.id for p in self.pages]
        if new_order_ids == current_ids:
            return
        self._push_undo()
        self.pages = [by_id[pid] for pid in new_order_ids]

    def most_common_page_size(self) -> tuple[float, float]:
        """Return the most frequent (width, height) in points across the document (rounded to 1pt)."""
        if not self.pages:
            return 595.0, 842.0
        sizes = [
            (round(w), round(h))
            for w, h in (self.get_page_size(i) for i in range(len(self.pages)))
        ]
        most_common = Counter(sizes).most_common(1)[0][0]
        return float(most_common[0]), float(most_common[1])

    def normalize_pages(
        self,
        page_indices: list[int],
        target_w: float,
        target_h: float,
        keep_aspect: bool = True,
        auto_orient: bool = True,
    ) -> int:
        """Resize the specified pages to fit `(target_w, target_h)` in PDF points.

        If `auto_orient` is True, landscape pages are matched to the landscape version
        of the target size and portrait pages to the portrait version.
        If `keep_aspect` is True, content is proportionally scaled and centered on a blank
        page of the exact target size (zero distortion).
        Returns the number of normalized pages.
        """
        valid_indices = [i for i in page_indices if 0 <= i < len(self.pages)]
        if not valid_indices:
            return 0

        self._push_undo()
        changed = 0
        for idx in valid_indices:
            item = self.pages[idx]
            cur_w, cur_h = self.get_page_size(idx)

            tw, th = float(target_w), float(target_h)
            if auto_orient and ((cur_w > cur_h) != (tw > th)):
                tw, th = th, tw

            # Build a standalone 1-page PDF with current rotation & whiteouts baked in as vector
            single_bytes = self._bake_single_page_bytes(idx, mode="overlay", raster_dpi=200)
            src_reader = PdfReader(io.BytesIO(single_bytes))
            # Attach source page to a temporary writer before modifying rotation/contents (pypdf 7+)
            tmp_writer = PdfWriter()
            src_page = self._add_source_page(tmp_writer, src_reader.pages[0])
            self._carry_layers(tmp_writer, [src_reader])

            if int(src_page.rotation or 0) % 360 != 0:
                src_page.transfer_rotation_to_content()

            box = src_page.cropbox
            bx0, by0 = float(box.left), float(box.bottom)
            bw, bh = float(box.width), float(box.height)
            if bw <= 0 or bh <= 0:
                continue

            writer = PdfWriter()
            new_page = writer.add_blank_page(width=tw, height=th)
            if keep_aspect:
                scale = min(tw / bw, th / bh)
                tx = (tw - bw * scale) / 2.0 - bx0 * scale
                ty = (th - bh * scale) / 2.0 - by0 * scale
                tf = Transformation().scale(scale, scale).translate(tx, ty)
            else:
                sx = tw / bw
                sy = th / bh
                tf = Transformation().scale(sx, sy).translate(-bx0 * sx, -by0 * sy)

            new_page.merge_transformed_page(src_page, tf, over=True)
            self._restore_form_parents(writer, src_page, new_page)
            self._carry_layers(writer, [tmp_writer])
            self._rebuild_form(writer, [src_reader])
            out_buf = io.BytesIO()
            writer.write(out_buf)

            new_doc_id, _ = self._register_pdf_bytes(out_buf.getvalue())
            self.pages[idx] = PageItem(
                id=item.id,
                source_doc_id=new_doc_id,
                source_page_index=0,
                rotation_delta=0,
                whiteouts=[],
            )
            changed += 1

        return changed

    def crop_pages(
        self,
        page_indices: list[int],
        rect_disp_norm: tuple[float, float, float, float],
    ) -> int:
        """Crop the specified pages to `rect_disp_norm = (x1, y1, x2, y2)` in top-down
        normalized [0..1] coordinates of the currently displayed (rotated) page.
        Lossless vector crop; fully undoable via Ctrl+Z."""
        x1, y1, x2, y2 = rect_disp_norm
        u1, u2 = max(0.0, min(x1, x2)), min(1.0, max(x1, x2))
        v1, v2 = max(0.0, min(y1, y2)), min(1.0, max(y1, y2))
        if (u2 - u1) < 0.01 or (v2 - v1) < 0.01:
            return 0

        valid_indices = [i for i in page_indices if 0 <= i < len(self.pages)]
        if not valid_indices:
            return 0

        self._push_undo()
        changed = 0
        for idx in valid_indices:
            item = self.pages[idx]
            single_bytes = self._bake_single_page_bytes(idx, mode="overlay", raster_dpi=200)
            src_reader = PdfReader(io.BytesIO(single_bytes))
            writer = PdfWriter()
            page = self._add_source_page(writer, src_reader.pages[0])
            self._rebuild_form(writer, [src_reader])
            self._carry_layers(writer, [src_reader])

            if int(page.rotation or 0) % 360 != 0:
                page.transfer_rotation_to_content()

            box = page.cropbox
            bx0, by0 = float(box.left), float(box.bottom)
            bw, bh = float(box.width), float(box.height)
            if bw <= 0 or bh <= 0:
                continue

            # Convert top-down normalized [0..1] to PDF bottom-up coordinates
            nx0 = bx0 + u1 * bw
            nx1 = bx0 + u2 * bw
            ny0 = by0 + (1.0 - v2) * bh
            ny1 = by0 + (1.0 - v1) * bh

            new_rect = RectangleObject((nx0, ny0, nx1, ny1))
            page.mediabox = new_rect
            page.cropbox = new_rect

            out_buf = io.BytesIO()
            writer.write(out_buf)
            new_doc_id, _ = self._register_pdf_bytes(out_buf.getvalue())
            self.pages[idx] = PageItem(
                id=item.id,
                source_doc_id=new_doc_id,
                source_page_index=0,
                rotation_delta=0,
                whiteouts=[],
            )
            changed += 1

        return changed

    # --- Whiteout Operations ---

    def add_whiteout(self, page_index: int, shape: WhiteoutShape) -> None:
        if 0 <= page_index < len(self.pages):
            self._push_undo()
            self.pages[page_index].whiteouts.append(shape)

    def remove_whiteout(self, page_index: int, shape_id: str) -> None:
        if 0 <= page_index < len(self.pages):
            shapes = self.pages[page_index].whiteouts
            if any(s.id == shape_id for s in shapes):
                self._push_undo()
                self.pages[page_index].whiteouts = [s for s in shapes if s.id != shape_id]

    def clear_page_whiteouts(self, page_index: int) -> None:
        if 0 <= page_index < len(self.pages) and self.pages[page_index].whiteouts:
            self._push_undo()
            self.pages[page_index].whiteouts.clear()

    def update_whiteout_color(
        self, page_index: int, shape_id: str, color: tuple[int, int, int]
    ) -> None:
        if 0 <= page_index < len(self.pages):
            for s in self.pages[page_index].whiteouts:
                if s.id == shape_id:
                    if s.color != color:
                        self._push_undo()
                        for s2 in self.pages[page_index].whiteouts:
                            if s2.id == shape_id:
                                s2.color = color
                    break

    def translate_whiteout(
        self, page_index: int, shape_id: str, du: float, dv: float
    ) -> None:
        if 0 <= page_index < len(self.pages):
            for s in self.pages[page_index].whiteouts:
                if s.id == shape_id:
                    self._push_undo()
                    for s2 in self.pages[page_index].whiteouts:
                        if s2.id == shape_id:
                            s2.points = [
                                (max(0.0, min(1.0, u + du)), max(0.0, min(1.0, v + dv)))
                                for u, v in s2.points
                            ]
                    break

    def apply_whiteouts_to_page(
        self,
        page_index: int,
        mode: ApplyMode = "overlay",
        raster_dpi: int = 200,
    ) -> bool:
        """Permanently bake the staged whiteouts of `page_index` into that page
        using either 'overlay' (vector layer on top) or 'rasterize' (maximum security).
        Fully undoable via Ctrl+Z."""
        if not (0 <= page_index < len(self.pages)):
            return False
        item = self.pages[page_index]
        if not item.whiteouts:
            return False

        self._push_undo()
        # Added texts stay on top and editable: they are not part of the baked page
        texts, item.texts = item.texts, []
        try:
            baked_bytes = self._bake_single_page_bytes(
                page_index, mode=mode, raster_dpi=raster_dpi
            )
        finally:
            item.texts = texts
        for t in texts:  # the baked page includes the rotation
            t.u, t.v = source_to_display(t.u, t.v, item.rotation_delta)
            t.angle = (t.angle + item.rotation_delta) % 360
        new_doc_id, _ = self._register_pdf_bytes(baked_bytes)
        self.pages[page_index] = PageItem(
            id=item.id,
            source_doc_id=new_doc_id,
            source_page_index=0,
            rotation_delta=0,
            whiteouts=[],
            texts=texts,
        )
        return True

    # --- Added texts, page numbers & stamps ---

    def add_text(self, page_index: int, item: TextItem) -> None:
        self.add_texts({page_index: item})

    def add_texts(self, items: dict[int, TextItem], replace_kind: str | None = None) -> None:
        """Add one text per page in a single undo step. With `replace_kind`, texts of that
        kind already present anywhere in the document are removed first."""
        items = {i: t for i, t in items.items() if 0 <= i < len(self.pages) and not t.is_empty}
        if not items:
            return
        self._push_undo()
        if replace_kind:
            for p in self.pages:
                p.texts = [t for t in p.texts if t.kind != replace_kind]
        for i, t in items.items():
            self.pages[i].texts.append(t)

    def count_texts(self, kind: str) -> int:
        return sum(1 for p in self.pages for t in p.texts if t.kind == kind)

    def remove_texts_of_kind(self, kind: str) -> int:
        n = self.count_texts(kind)
        if n:
            self._push_undo()
            for p in self.pages:
                p.texts = [t for t in p.texts if t.kind != kind]
        return n

    def find_text_item(self, page_index: int, text_id: str) -> TextItem | None:
        if 0 <= page_index < len(self.pages):
            for t in self.pages[page_index].texts:
                if t.id == text_id:
                    return t
        return None

    def replace_text(self, page_index: int, item: TextItem) -> None:
        """Put `item` in place of the text with the same id."""
        if self.find_text_item(page_index, item.id) is None:
            return
        self._push_undo()
        page = self.pages[page_index]
        page.texts = [item if t.id == item.id else t for t in page.texts]

    def remove_text(self, page_index: int, text_id: str) -> None:
        if self.find_text_item(page_index, text_id) is not None:
            self._push_undo()
            page = self.pages[page_index]
            page.texts = [t for t in page.texts if t.id != text_id]

    def add_page_numbers(
        self, indices: list[int], template: str, position: str, size: float, first: int = 1
    ) -> int:
        """Number the given pages, replacing earlier numbers. `position` is
        "<top|bottom>_<left|center|right>"; {n} and {tot} are filled in."""
        margin = 28.0
        row, align = position.split("_")
        items = {}
        for k, idx in enumerate(indices):
            w, h = self.get_page_size(idx)
            rot = self.pages[idx].rotation_delta
            text = template.replace("{n}", str(first + k)).replace(
                "{tot}", str(first + len(indices) - 1)
            )
            t = TextItem(kind="number", text=text, size=size, align=align, angle=-rot % 360)
            box = text_box(t)
            x = {"left": margin, "center": w / 2.0, "right": w - margin}[align]
            y = margin if row == "top" else h - margin - (box[3] - box[1])
            t.u, t.v = display_to_source(x / w, y / h, rot)
            items[idx] = t
        self.add_texts(items, replace_kind="number")
        return len(items)

    def add_stamp(
        self,
        indices: list[int],
        text: str,
        color: tuple[int, int, int],
        opacity: float,
        diagonal: bool,
    ) -> int:
        """Stamp the given pages, replacing earlier stamps."""
        items = {}
        for idx in indices:
            w, h = self.get_page_size(idx)
            rot = self.pages[idx].rotation_delta
            t = TextItem(kind="stamp", text=text, bold=True, color=color, opacity=opacity)
            if diagonal:
                t.align, t.middle, t.size = "center", True, 100.0
                box = text_box(t)
                room = math.hypot(w, h) * 0.62
                t.size = min(100.0 * room / max(box[2] - box[0], 1.0), min(w, h) * 0.3)
                angle = -math.degrees(math.atan2(h, w))
                x, y = w / 2.0, h / 2.0
            else:
                t.align, t.size = "right", max(10.0, min(w, h) * 0.04)
                angle, x, y = 0.0, w - 28.0, 28.0
            t.angle = (angle - rot) % 360
            t.u, t.v = display_to_source(x / w, y / h, rot)
            items[idx] = t
        self.add_texts(items, replace_kind="stamp")
        return len(items)

    # --- Bookmarks, links & metadata ---

    def _current_index_of(self, doc_id: str, source_index: int) -> int | None:
        """Where a page of a source document is now, if it is still there."""
        for i, p in enumerate(self.pages):
            if doc_id == self._main_doc_id and self._origin_index.get(p.id) == source_index:
                return i
            if p.source_doc_id == doc_id and p.source_page_index == source_index:
                return i
        return None

    def outline_entries(self) -> list[tuple[int, str, int]]:
        """Bookmarks of the opened document as (level, title, current page index)."""
        src = self._sources.get(self._main_doc_id or "")
        if src is None:
            return []
        where = {
            self._origin_index[p.id]: i
            for i, p in enumerate(self.pages)
            if p.id in self._origin_index
        }
        out: list[tuple[int, str, int]] = []

        def walk(entries: list, level: int) -> None:
            for entry in entries:
                if isinstance(entry, list):
                    walk(entry, level + 1)
                    continue
                try:
                    target = where.get(src.reader.get_destination_page_number(entry))
                    if target is not None:
                        out.append((level, str(entry.title), target))
                except Exception:
                    continue

        try:
            walk(src.reader.outline, 0)
        except Exception:
            pass  # damaged bookmarks: show the ones read so far
        return out

    def page_links(self, page_index: int) -> list[tuple[tuple[float, float, float, float], object]]:
        """Links of a page as (normalized source rect, target): a page index or an address."""
        if not (0 <= page_index < len(self.pages)):
            return []
        item = self.pages[page_index]
        doc = self._sources[item.source_doc_id].poppler_doc
        page = doc.get_page(item.source_page_index)
        w, h = page.get_size()
        if w <= 0 or h <= 0:
            return []
        links = []
        mappings = page.get_link_mapping()
        for m in mappings:
            target: object = None
            # Keep `action` alive while reading its parts: they live in its memory
            action = m.action
            kind = action.any.type
            if kind == Poppler.ActionType.URI:
                target = action.uri.uri
            elif kind == Poppler.ActionType.GOTO_DEST:
                goto = action.goto_dest
                dest = goto.dest
                if dest is not None and dest.type == Poppler.DestType.NAMED:
                    dest = doc.find_dest(dest.named_dest)
                if dest is not None and dest.page_num > 0:
                    target = self._current_index_of(item.source_doc_id, dest.page_num - 1)
            if target is None:
                continue
            a = m.area
            rect = (a.x1 / w, 1.0 - a.y2 / h, a.x2 / w, 1.0 - a.y1 / h)
            links.append((rect, target))
        return links

    def metadata_entries(self) -> list[tuple[str, str]]:
        """Metadata that a normal save carries over."""
        src = self._sources.get(self._main_doc_id or "")
        if src is None or self.strip_metadata:
            return []
        try:
            return [
                (k.lstrip("/"), str(v))
                for k, v in (src.reader.metadata or {}).items()
                if v is not None and str(v).strip() and k != "/Producer"
            ]
        except Exception:
            return []

    def request_strip_metadata(self) -> None:
        self.strip_metadata = True
        self.dirty = True

    # --- Rendering ---

    def get_page_size(self, page_index: int) -> tuple[float, float]:
        """Return (width, height) in points of the page after rotation_delta."""
        item = self.pages[page_index]
        src = self._sources[item.source_doc_id]
        page = src.poppler_doc.get_page(item.source_page_index)
        w_pt, h_pt = page.get_size()
        if item.rotation_delta % 180 == 90:
            return h_pt, w_pt
        return w_pt, h_pt

    @staticmethod
    def _draw_whiteouts_cairo(
        ctx: cairo.Context,
        w_pt: float,
        h_pt: float,
        whiteouts: list[WhiteoutShape],
        pre_rotation: int = 0,
    ) -> None:
        for wo in whiteouts:
            r, g, b = wo.rgb_float()
            ctx.set_source_rgb(r, g, b)
            if wo.kind == "rect" and len(wo.points) >= 2:
                u1, v1, u2, v2 = wo.normalized_rect()
                corners = [(u1, v1), (u2, v1), (u2, v2), (u1, v2)]
                mapped = [display_to_source(u, v, pre_rotation) for u, v in corners]
                ctx.move_to(mapped[0][0] * w_pt, mapped[0][1] * h_pt)
                for mx, my in mapped[1:]:
                    ctx.line_to(mx * w_pt, my * h_pt)
                ctx.close_path()
                ctx.fill()
            elif wo.kind == "polygon" and len(wo.points) >= 3:
                mapped = [display_to_source(u, v, pre_rotation) for u, v in wo.points]
                ctx.move_to(mapped[0][0] * w_pt, mapped[0][1] * h_pt)
                for mx, my in mapped[1:]:
                    ctx.line_to(mx * w_pt, my * h_pt)
                ctx.close_path()
                ctx.fill()

    @staticmethod
    def _draw_texts_cairo(
        ctx: cairo.Context,
        w_pt: float,
        h_pt: float,
        texts: list[TextItem],
        pre_rotation: int = 0,
    ) -> None:
        for t in texts:
            x, y = display_to_source(t.u, t.v, pre_rotation)
            ctx.save()
            ctx.translate(x * w_pt, y * h_pt)
            ctx.rotate(math.radians(t.angle - pre_rotation))
            if t.image:
                surface = _image_surface(t.image)
                k = t.width / surface.get_width()
                ctx.scale(k, t.width * t.ratio / surface.get_height())
                ctx.set_source_surface(surface, 0, 0)
                ctx.paint_with_alpha(t.opacity) if t.opacity < 1 else ctx.paint()
                ctx.restore()
                continue
            r, g, b = (c / 255.0 for c in t.color)
            ctx.set_source_rgba(r, g, b, t.opacity)
            _set_text_font(ctx, t)
            for row, lx, ly in _text_layout(t)[0]:
                ctx.move_to(lx, ly)
                ctx.show_text(row)
            ctx.restore()

    @staticmethod
    def _apply_display_rotation(ctx: cairo.Context, rot: int, px_w: int, px_h: int) -> None:
        if rot == 90:
            ctx.translate(px_w, 0)
            ctx.rotate(math.pi / 2.0)
        elif rot == 180:
            ctx.translate(px_w, px_h)
            ctx.rotate(math.pi)
        elif rot == 270:
            ctx.translate(0, px_h)
            ctx.rotate(-math.pi / 2.0)

    def render_texts_argb(
        self, page_index: int, texts: list[TextItem], px_w: int, px_h: int
    ) -> tuple[bytes, int] | None:
        """`texts` alone on a transparent image as large as the page: (pixels, stride)."""
        item = self.pages[page_index]
        if not texts:
            return None
        disp_w, _ = self.get_page_size(page_index)
        w_pt, h_pt = self._source_page_size(item)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, px_w, px_h)
        ctx = cairo.Context(surface)
        self._apply_display_rotation(ctx, item.rotation_delta % 360, px_w, px_h)
        ctx.scale(px_w / disp_w, px_w / disp_w)
        self._draw_texts_cairo(ctx, w_pt, h_pt, texts)
        surface.flush()
        return bytes(surface.get_data()), surface.get_stride()

    def _source_page_size(self, item: PageItem) -> tuple[float, float]:
        doc = self._sources[item.source_doc_id].poppler_doc
        return doc.get_page(item.source_page_index).get_size()

    def _render_to_pil(
        self,
        page_index: int,
        scale: float,
        include_whiteouts: bool,
        max_pixels: int = MAX_SCREEN_PIXELS,
        vector_only: bool = False,
    ) -> Image.Image:
        item = self.pages[page_index]
        src = self._sources[item.source_doc_id]
        page = src.poppler_doc.get_page(item.source_page_index)
        w_pt, h_pt = page.get_size()

        rot = item.rotation_delta % 360
        disp_w, disp_h = (h_pt, w_pt) if rot % 180 == 90 else (w_pt, h_pt)
        scale = self._capped_scale(disp_w, disp_h, scale, max_pixels)
        px_w = max(1, int(round(disp_w * scale)))
        px_h = max(1, int(round(disp_h * scale)))

        surface = cairo.ImageSurface(cairo.FORMAT_RGB24, px_w, px_h)
        ctx = cairo.Context(surface)
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        ctx.paint()

        self._apply_display_rotation(ctx, rot, px_w, px_h)
        ctx.scale(scale, scale)
        if vector_only:
            view = self._get_vector_view(item)
            view.poppler_doc.get_page(0).render(ctx)
            self._draw_ocr_words(ctx, view.ocr_words)
        else:
            page.render(ctx)

        if include_whiteouts and item.whiteouts:
            self._draw_whiteouts_cairo(ctx, w_pt, h_pt, item.whiteouts, pre_rotation=0)
        if include_whiteouts and item.texts:
            self._draw_texts_cairo(ctx, w_pt, h_pt, item.texts)

        surface.flush()
        im = Image.frombuffer(
            "RGB",
            (px_w, px_h),
            surface.get_data(),
            "raw",
            "BGRX",
            surface.get_stride(),
            1,
        )
        return im.copy()

    # --- Text/vector view (no images) ---

    def _get_vector_view(self, item: PageItem) -> _VectorView:
        """Build (or reuse) the image-free version of a page. Display only: the
        document itself is never changed."""
        key = (item.source_doc_id, item.source_page_index)
        view = self._vector_views.pop(key, None)
        if view is None:
            view = self._build_vector_view(*key)
        self._vector_views[key] = view  # most recently used goes last
        while len(self._vector_views) > 12:
            self._vector_views.pop(next(iter(self._vector_views)))
        return view

    def _build_vector_view(self, doc_id: str, page_index: int) -> _VectorView:
        writer = PdfWriter()
        page = writer.add_page(self._reader(doc_id).pages[page_index])
        self._carry_layers(writer, [self._reader(doc_id)])
        self._drop_removed_pages(writer)

        # Turn every image into an empty form: whatever draws it now draws nothing
        for obj in writer._objects:
            if isinstance(obj, StreamObject) and obj.get("/Subtype") == "/Image":
                obj.clear()
                obj[NameObject("/Type")] = NameObject("/XObject")
                obj[NameObject("/Subtype")] = NameObject("/Form")
                obj[NameObject("/BBox")] = ArrayObject([NumberObject(0)] * 4)
                obj._data = b""
                if hasattr(obj, "decoded_self"):
                    obj.decoded_self = None
        _filter_content(writer, page, _INLINE_IMAGE_RE, _drop_inline_images)
        visible_doc = _writer_to_poppler(writer)

        words: list = []
        streams = [page.get_contents()] + [
            o
            for o in writer._objects
            if isinstance(o, StreamObject) and o.get("/Subtype") == "/Form"
        ]
        if any(s is not None and _INVISIBLE_TEXT_RE.search(s.get_data()) for s in streams):
            _filter_content(writer, page, None, _keep_invisible_text)
            words = _layout_words(_writer_to_poppler(writer).get_page(0))
        return _VectorView(poppler_doc=visible_doc, ocr_words=words)

    @staticmethod
    def _draw_ocr_words(ctx: cairo.Context, words: list) -> None:
        """Draw OCR words with a readable font, fitted to the recognized boxes."""
        ctx.save()
        ctx.set_source_rgb(0.0, 0.0, 0.0)
        ctx.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        for text, x1, y1, x2, y2, angle in words:
            w, h = x2 - x1, y2 - y1
            length, thick = (w, h) if angle % 180 == 0 else (h, w)
            if length <= 0 or thick <= 0:
                continue
            ctx.set_font_size(thick * 0.85)
            advance = ctx.text_extents(text).x_advance
            if advance <= 0:
                continue
            # Follow the recognized width, but never squeeze or stretch letters too much
            stretch = max(0.75, min(1.35, length / advance))
            ctx.save()
            ctx.translate((x1 + x2) / 2.0, (y1 + y2) / 2.0)
            ctx.rotate(math.radians(angle))
            ctx.translate(-stretch * advance / 2.0, thick * 0.3)
            ctx.scale(stretch, 1.0)
            ctx.move_to(0, 0)
            ctx.show_text(text)
            ctx.restore()
        ctx.restore()

    @staticmethod
    def _capped_scale(w_pt: float, h_pt: float, scale: float, max_pixels: int) -> float:
        """Reduce `scale` if the page would exceed the pixel limits."""
        if w_pt <= 0 or h_pt <= 0:
            return scale
        return min(
            scale,
            math.sqrt(max_pixels / (w_pt * h_pt)),
            MAX_SURFACE_SIDE / max(w_pt, h_pt),
        )

    def render_page_rgb(
        self,
        page_index: int,
        scale: float = 1.5,
        include_whiteouts: bool = False,
        vector_only: bool = False,
    ) -> tuple[bytes, int, int, int]:
        im = self._render_to_pil(
            page_index,
            scale=scale,
            include_whiteouts=include_whiteouts,
            vector_only=vector_only,
        )
        w, h = im.size
        return im.tobytes("raw", "RGB"), w, h, w * 3

    def export_images(self, targets: dict[int, Path], dpi: int) -> None:
        """Save pages as images: {page index: output path}, PNG or JPEG by extension."""
        for index, path in targets.items():
            im = self._render_to_pil(
                index, scale=dpi / 72.0, include_whiteouts=True, max_pixels=MAX_EXPORT_PIXELS
            )
            buf = io.BytesIO()
            if path.suffix.lower() == ".png":
                im.save(buf, format="PNG", dpi=(dpi, dpi))
            else:
                im.save(buf, format="JPEG", quality=92, dpi=(dpi, dpi))
            atomic_write_bytes(path, buf.getvalue())

    # --- Text Search & Vector Text Selection ---

    def search_text(self, query: str) -> list[SearchMatch]:
        """Search for `query` across all pages and return every occurrence."""
        q = query.strip()
        if not q:
            return []
        results: list[SearchMatch] = []
        for idx, item in enumerate(self.pages):
            src = self._sources[item.source_doc_id]
            page = src.poppler_doc.get_page(item.source_page_index)
            w_pt, h_pt = page.get_size()
            if w_pt <= 0 or h_pt <= 0:
                continue
            matches = page.find_text(q)
            for r in matches:
                # Poppler.Page.find_text returns bottom-up PDF coordinates -> convert to top-down
                u1 = max(0.0, min(1.0, r.x1 / w_pt))
                u2 = max(0.0, min(1.0, r.x2 / w_pt))
                v1 = max(0.0, min(1.0, (h_pt - r.y2) / h_pt))
                v2 = max(0.0, min(1.0, (h_pt - r.y1) / h_pt))

                # Extract surrounding line text as snippet (top-down rect for get_text_for_area)
                area = Poppler.Rectangle()
                area.x1 = max(0.0, r.x1 - 120.0)
                area.x2 = min(w_pt, r.x2 + 160.0)
                area.y1 = max(0.0, (h_pt - r.y2) - 4.0)
                area.y2 = min(h_pt, (h_pt - r.y1) + 4.0)
                try:
                    raw_snip = page.get_text_for_area(area) or ""
                except Exception:
                    raw_snip = q
                snippet = " ".join(raw_snip.split())
                if len(snippet) > 90:
                    snippet = snippet[:87] + "..."
                results.append(SearchMatch(page_index=idx, rect_norm=(u1, v1, u2, v2), snippet=snippet))
        return results

    def render_match_preview_rgb(
        self, match: SearchMatch, width_px: int = 236, height_px: int = 64
    ) -> tuple[bytes, int, int, int]:
        """Render a cropped visual preview of a search match with yellow highlight."""
        item = self.pages[match.page_index]
        src = self._sources[item.source_doc_id]
        page = src.poppler_doc.get_page(item.source_page_index)
        w_pt, h_pt = page.get_size()

        u1, v1, u2, v2 = match.rect_norm
        cx_pt = ((u1 + u2) / 2.0) * w_pt
        cy_pt = ((v1 + v2) / 2.0) * h_pt

        # Render around match at readable zoom (~1.1x)
        scale = 1.15
        view_w_pt = width_px / scale
        view_h_pt = height_px / scale
        ox_pt = max(0.0, min(max(0.0, w_pt - view_w_pt), cx_pt - view_w_pt / 2.0))
        oy_pt = max(0.0, min(max(0.0, h_pt - view_h_pt), cy_pt - view_h_pt / 2.0))

        surface = cairo.ImageSurface(cairo.FORMAT_RGB24, width_px, height_px)
        ctx = cairo.Context(surface)
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        ctx.paint()

        ctx.scale(scale, scale)
        ctx.translate(-ox_pt, -oy_pt)
        page.render(ctx)

        # Highlight matched rectangle in translucent yellow
        ctx.set_source_rgba(1.0, 0.88, 0.1, 0.48)
        ctx.rectangle(u1 * w_pt - 1, v1 * h_pt - 1, (u2 - u1) * w_pt + 2, (v2 - v1) * h_pt + 2)
        ctx.fill()

        surface.flush()
        im = Image.frombuffer(
            "RGB",
            (width_px, height_px),
            surface.get_data(),
            "raw",
            "BGRX",
            surface.get_stride(),
            1,
        ).copy()
        return im.tobytes("raw", "RGB"), width_px, height_px, width_px * 3

    def select_text_in_rect(
        self,
        page_index: int,
        p1_src_norm: tuple[float, float],
        p2_src_norm: tuple[float, float],
    ) -> tuple[str, list[tuple[float, float, float, float]]]:
        """Select vector text between two normalized source-page points.
        Returns (selected_text, list_of_normalized_highlight_rects)."""
        if not (0 <= page_index < len(self.pages)):
            return "", []
        item = self.pages[page_index]
        src = self._sources[item.source_doc_id]
        page = src.poppler_doc.get_page(item.source_page_index)
        w_pt, h_pt = page.get_size()
        if w_pt <= 0 or h_pt <= 0:
            return "", []

        sel = Poppler.Rectangle()
        sel.x1 = p1_src_norm[0] * w_pt
        sel.y1 = p1_src_norm[1] * h_pt
        sel.x2 = p2_src_norm[0] * w_pt
        sel.y2 = p2_src_norm[1] * h_pt

        text = page.get_selected_text(Poppler.SelectionStyle.GLYPH, sel) or ""
        if not text:
            return "", []

        # Collect glyph rects overlapping the selection box and merge per line for clean highlighting
        ok, glyph_rects = page.get_text_layout()
        if not ok or not glyph_rects:
            x1, x2 = min(p1_src_norm[0], p2_src_norm[0]), max(p1_src_norm[0], p2_src_norm[0])
            y1, y2 = min(p1_src_norm[1], p2_src_norm[1]), max(p1_src_norm[1], p2_src_norm[1])
            return text, [(x1, y1, x2, y2)]

        # Determine start/end in reading order (top-to-bottom, left-to-right)
        sx1, sy1 = sel.x1, sel.y1
        sx2, sy2 = sel.x2, sel.y2
        if sy1 > sy2 + 4.0 or (abs(sy1 - sy2) <= 4.0 and sx1 > sx2):
            sx1, sy1, sx2, sy2 = sx2, sy2, sx1, sy1

        chosen: list[tuple[float, float, float, float]] = []
        for g in glyph_rects:
            gx = (g.x1 + g.x2) * 0.5
            gy = (g.y1 + g.y2) * 0.5
            if g.y2 < sy1 - 2.0 or g.y1 > sy2 + 2.0:
                continue
            # Single-line selection
            if abs(sy2 - sy1) <= max(10.0, (g.y2 - g.y1) * 0.9):
                if g.x2 < min(sx1, sx2) or g.x1 > max(sx1, sx2):
                    continue
            else:
                # Multi-line selection: first line starts at sx1, last line ends at sx2
                if g.y1 <= sy1 <= g.y2 and gx < sx1:
                    continue
                if g.y1 <= sy2 <= g.y2 and gx > sx2:
                    continue
            chosen.append((g.x1 / w_pt, g.y1 / h_pt, g.x2 / w_pt, g.y2 / h_pt))

        if not chosen:
            return text, []

        # Merge adjacent glyph rects on the same visual line
        merged: list[list[float]] = []
        for r in chosen:
            if (
                merged
                and abs(r[1] - merged[-1][1]) < 0.012
                and abs(r[3] - merged[-1][3]) < 0.012
                and r[0] <= merged[-1][2] + 0.02
            ):
                merged[-1][0] = min(merged[-1][0], r[0])
                merged[-1][1] = min(merged[-1][1], r[1])
                merged[-1][2] = max(merged[-1][2], r[2])
                merged[-1][3] = max(merged[-1][3], r[3])
            else:
                merged.append([r[0], r[1], r[2], r[3]])

        return text, [(m[0], m[1], m[2], m[3]) for m in merged]

    # --- Internal Baking & Export ---

    def _build_overlay_reader(self, items: list[PageItem]) -> PdfReader:
        """One PDF with the whiteouts and texts of each item, a page per item.
        A single file lets all pages share the same embedded fonts."""
        buf = io.BytesIO()
        surface = cairo.PDFSurface(buf, 1, 1)
        ctx = cairo.Context(surface)
        for item in items:
            src_page = self._reader(item.source_doc_id).pages[item.source_page_index]
            box = src_page.cropbox
            raw_w, raw_h = float(box.width), float(box.height)
            raw_rot = int(src_page.rotation or 0) % 360
            surface.set_size(raw_w, raw_h)
            self._draw_whiteouts_cairo(ctx, raw_w, raw_h, item.whiteouts, pre_rotation=raw_rot)
            self._draw_texts_cairo(ctx, raw_w, raw_h, item.texts, pre_rotation=raw_rot)
            surface.show_page()
        surface.finish()
        buf.seek(0)
        return PdfReader(buf)

    def _bake_single_page_bytes(
        self,
        page_index: int,
        mode: ApplyMode = "overlay",
        raster_dpi: int = 200,
        jpeg_quality: int = 92,
    ) -> bytes:
        item = self.pages[page_index]
        writer = PdfWriter()
        if mode == "rasterize":
            w_pt, h_pt = self.get_page_size(page_index)
            scale = self._capped_scale(w_pt, h_pt, raster_dpi / 72.0, MAX_EXPORT_PIXELS)
            im = self._render_to_pil(
                page_index, scale=scale, include_whiteouts=True, max_pixels=MAX_EXPORT_PIXELS
            )
            buf = io.BytesIO()
            # Use the real resolution, so the page keeps its size even when capped
            im.save(buf, format="PDF", resolution=scale * 72.0, quality=jpeg_quality)
            return buf.getvalue()

        self._add_vector_page(writer, item)
        self._rebuild_form(writer, [self._reader(item.source_doc_id)])
        self._carry_layers(writer, [self._reader(item.source_doc_id)])
        out_buf = io.BytesIO()
        writer.write(out_buf)
        return out_buf.getvalue()

    @staticmethod
    def _add_source_page(writer: PdfWriter, src_page: PageObject) -> PageObject:
        """`writer.add_page` that also keeps the parent fields of form widgets, which
        pypdf drops (for example the group that ties radio buttons together)."""
        page = writer.add_page(src_page)
        PDFDocumentModel._restore_form_parents(writer, src_page, page)
        return page

    @staticmethod
    def _restore_form_parents(writer: PdfWriter, src_page: PageObject, page: PageObject) -> None:
        old = [a.get_object() for a in (src_page.get("/Annots") or [])]
        new = [a.get_object() for a in (page.get("/Annots") or [])]
        if len(old) != len(new):
            return
        # Parents already copied into this writer, so widgets on other pages join them
        copied = writer.__dict__.setdefault("_kolumella_parents", {})
        for src_child, child in zip(old, new):
            if src_child.get("/Subtype") != "/Widget":
                continue
            depth = 0
            while "/Parent" in src_child and depth < 20:
                depth += 1
                ref = src_child.raw_get("/Parent")
                src_parent = ref.get_object()
                key = (id(src_parent), getattr(ref, "idnum", 0))
                known = key in copied
                if not known:
                    parent = DictionaryObject()
                    for k, v in src_parent.items():
                        if k not in ("/Kids", "/Parent"):
                            parent[NameObject(k)] = v.clone(writer)
                    copied[key] = writer._add_object(parent)
                child[NameObject("/Parent")] = copied[key]
                if known:
                    break
                child, src_child = copied[key].get_object(), src_parent

    @staticmethod
    def _rebuild_form(writer: PdfWriter, readers: list[PdfReader]) -> None:
        """Recreate the form from the widgets on the pages, so fields stay fillable.
        Fields that held a signature are left out: that signature is no longer valid."""
        roots: dict[int, DictionaryObject] = {}
        kids: dict[int, list] = {}
        for page in writer.pages:
            for ref in page.get("/Annots") or []:
                node = ref.get_object()
                if node.get("/Subtype") != "/Widget":
                    continue
                if node.indirect_reference is None:
                    continue
                chain = [node]
                while "/Parent" in chain[-1] and len(chain) < 20:
                    chain.append(chain[-1]["/Parent"].get_object())
                field_type = next((n["/FT"] for n in chain if "/FT" in n), None)
                if field_type is None or not any("/T" in n for n in chain):
                    continue
                if field_type == "/Sig" and any("/V" in n for n in chain):
                    for n in chain:
                        n.pop("/V", None)
                        n.pop("/FT", None)
                    continue
                for child, parent in zip(chain, chain[1:]):
                    refs = kids.setdefault(parent.indirect_reference.idnum, [])
                    if child.indirect_reference not in refs:
                        refs.append(child.indirect_reference)
                    parent[NameObject("/Kids")] = ArrayObject(refs)
                roots[chain[-1].indirect_reference.idnum] = chain[-1]
        if not roots:
            return

        fields, by_name = ArrayObject(), {}
        for root in roots.values():
            name = str(root.get("/T", ""))
            twin = by_name.get(name)
            if twin is not None:
                if "/Kids" in twin and "/Kids" in root and twin.get("/FT") == root.get("/FT"):
                    # The same group split over pages that were edited separately
                    for kid in root["/Kids"]:
                        kid.get_object()[NameObject("/Parent")] = twin.indirect_reference
                        twin["/Kids"].append(kid)
                    continue
                n = 2
                while f"{name}_{n}" in by_name:
                    n += 1
                name = f"{name}_{n}"
                root[NameObject("/T")] = TextStringObject(name)
            by_name[name] = root
            fields.append(root.indirect_reference)

        form = DictionaryObject({NameObject("/Fields"): fields})
        for reader in readers:
            try:
                old = reader.root_object.get("/AcroForm")
                old = old.get_object() if old is not None else None
            except Exception:
                old = None
            if old:
                for k in ("/DA", "/DR", "/NeedAppearances"):  # default font and style
                    if k in old:
                        form[NameObject(k)] = old.raw_get(k).clone(writer)
                break
        writer.root_object[NameObject("/AcroForm")] = writer._add_object(form)

    def _add_vector_page(
        self, writer: PdfWriter, item: PageItem, overlay_page: PageObject | None = None
    ) -> None:
        """Append `item` to `writer` as vector content, with whiteouts, texts and rotation.
        Adding pages to the same writer lets them share fonts and images."""
        reader = self._reader(item.source_doc_id)
        page = self._add_source_page(writer, reader.pages[item.source_page_index])

        if item.whiteouts or item.texts:
            if overlay_page is None:
                overlay_page = self._build_overlay_reader([item]).pages[0]
            box = page.cropbox
            tx = float(box.left)
            ty = float(box.bottom)
            if abs(tx) > 1e-4 or abs(ty) > 1e-4:
                page.merge_transformed_page(
                    overlay_page,
                    Transformation().translate(tx, ty),
                    over=True,
                )
            else:
                page.merge_page(overlay_page, over=True)

        if item.rotation_delta % 360 != 0:
            page.rotate(item.rotation_delta)

    @staticmethod
    def _drop_removed_pages(writer: PdfWriter) -> None:
        """Blank pages that were pulled in only because a link points to them.
        Without this, the content of a deleted page would stay hidden in the file."""
        kept = {p.indirect_reference.idnum for p in writer.pages}
        for num, obj in enumerate(writer._objects, start=1):
            if (
                num not in kept
                and isinstance(obj, DictionaryObject)
                and obj.get("/Type") == "/Page"
            ):
                obj.clear()

    @staticmethod
    def _carry_layers(writer: PdfWriter, sources: list) -> None:
        """Keep the layers (optional content) of the copied pages: without this list,
        content that the author had hidden would become visible."""
        groups, off, order, locked, radio = ([] for _ in range(5))
        states: dict[str, bool] = {}
        for source in sources:
            root = source.root_object
            try:
                props = root.get("/OCProperties")
                props = props.get_object() if props is not None else None
                all_refs = list((props or {}).get("/OCGs") or [])
                config = (props or {}).get("/D")
                config = config.get_object() if config is not None else {}
            except Exception:
                continue
            if not all_refs:
                continue

            def ids(key: str) -> set[int]:
                return {getattr(r, "idnum", -1) for r in (config.get(key) or [])}  # noqa: B023

            hidden = ids("/OFF")
            if config.get("/BaseState") == "/OFF":
                shown = ids("/ON")
                hidden = {r.idnum for r in all_refs if r.idnum not in shown}
            for ref in all_refs:
                new = ref.clone(writer)
                groups.append(new)
                is_off = ref.idnum in hidden
                if is_off:
                    off.append(new)
                group = new.get_object()
                name = str(group.get("/Name", ""))
                if states.setdefault(name, is_off) != is_off:
                    # Same name, different state: keep them from being merged as duplicates
                    group[NameObject("/KolumellaState")] = NameObject("/OFF" if is_off else "/ON")
            for key, target in (("/Order", order), ("/Locked", locked), ("/RBGroups", radio)):
                if config.get(key):
                    target.extend(ArrayObject(config[key]).clone(writer))
        if not groups:
            return
        view = DictionaryObject({NameObject("/OFF"): ArrayObject(off)})
        for key, values in (("/Order", order), ("/Locked", locked), ("/RBGroups", radio)):
            if values:
                view[NameObject(key)] = ArrayObject(values)
        writer.root_object[NameObject("/OCProperties")] = DictionaryObject(
            {NameObject("/OCGs"): ArrayObject(groups), NameObject("/D"): view}
        )

    def _copy_attachments(self, writer: PdfWriter) -> None:
        """Carry over the files attached to the documents in use."""
        found: dict[str, object] = {}
        for src in self._all_sources():
            root = src.reader.root_object

            def walk(node, depth: int = 0) -> None:
                node = node.get_object()
                names = node.get("/Names") or []
                for name, spec in zip(names[0::2], names[1::2]):
                    key, n = str(name.get_object()), 2
                    while key in found:
                        key = f"{name.get_object()} ({n})"
                        n += 1
                    found[key] = spec.clone(writer)
                if depth < 20:
                    for kid in node.get("/Kids") or []:
                        walk(kid, depth + 1)

            try:
                tree = root.get("/Names")
                tree = tree.get_object().get("/EmbeddedFiles") if tree is not None else None
                if tree is not None:
                    walk(tree)
                if "/AF" in root and "/AF" not in writer.root_object:
                    writer.root_object[NameObject("/AF")] = root["/AF"].clone(writer)
            except Exception:
                continue  # damaged attachments must not prevent saving
        if found:
            flat = ArrayObject()
            for key in sorted(found):
                flat.extend([TextStringObject(key), found[key]])
            names = writer.root_object.get("/Names")
            names = names.get_object() if names is not None else DictionaryObject()
            names[NameObject("/EmbeddedFiles")] = DictionaryObject({NameObject("/Names"): flat})
            writer.root_object[NameObject("/Names")] = names

    def _copy_page_labels(self, writer: PdfWriter, items: list[PageItem]) -> None:
        """Keep the language and the page names (i, ii, 1, 2, A-1…) of the opened document."""
        src = self._sources.get(self._main_doc_id or "")
        if src is None:
            return
        try:
            root = src.reader.root_object
            if "/Lang" in root:
                writer.root_object[NameObject("/Lang")] = TextStringObject(str(root["/Lang"]))
            if "/PageLabels" not in root:
                return
            labels = src.reader.page_labels
            nums = ArrayObject()
            for i, p in enumerate(items):
                old = self._origin_index.get(p.id)
                text = labels[old] if old is not None and old < len(labels) else str(i + 1)
                nums.extend(
                    [NumberObject(i), DictionaryObject({NameObject("/P"): TextStringObject(text)})]
                )
            writer.root_object[NameObject("/PageLabels")] = DictionaryObject(
                {NameObject("/Nums"): nums}
            )
        except Exception:
            return  # damaged labels must not prevent saving

    def _copy_metadata_and_outline(self, writer: PdfWriter, items: list[PageItem]) -> None:
        """Carry over title/author and the bookmarks of the pages being written."""
        src = self._sources.get(self._main_doc_id or "")
        if src is None:
            return
        if not self.strip_metadata:
            try:
                meta = src.reader.metadata or {}
                writer.add_metadata(
                    {k: str(v) for k, v in meta.items() if v is not None and k != "/Producer"}
                )
            except Exception:
                pass  # damaged metadata must not prevent saving

        new_index = {
            self._origin_index[p.id]: i
            for i, p in enumerate(items)
            if p.id in self._origin_index
        }

        def add(entries: list, parent) -> None:
            last = parent
            for entry in entries:
                if isinstance(entry, list):
                    add(entry, last)
                    continue
                last = parent  # children of a dropped bookmark move up one level
                try:
                    old = src.reader.get_destination_page_number(entry)
                    if old in new_index:
                        last = writer.add_outline_item(
                            str(entry.title), new_index[old], parent=parent
                        )
                except Exception:
                    continue

        try:
            add(src.reader.outline, None)
        except Exception:
            pass  # damaged bookmarks must not prevent saving

    def export_pdf(
        self,
        output_path: str | Path,
        mode: ExportMode = "overlay",
        raster_dpi: int = 200,
        jpeg_quality: int = 92,
        indices: list[int] | None = None,
        password: str = "",
    ) -> None:
        """Write the document to `output_path`. It does not change the document state:
        call `mark_saved` when the file is the user's own save, not a temporary copy.
        `indices` limits the output to some pages; `password` encrypts it (AES-256)."""
        writer = PdfWriter()
        if indices is None:
            indices = list(range(len(self.pages)))
        items = [self.pages[i] for i in indices]

        def rasterized(item: PageItem) -> bool:
            return mode == "rasterize_all" or (
                mode == "rasterize_modified" and len(item.whiteouts) > 0
            )

        overlaid = [p for p in items if (p.whiteouts or p.texts) and not rasterized(p)]
        overlays = {}
        if overlaid:
            overlay_pages = self._build_overlay_reader(overlaid).pages
            overlays = {p.id: overlay_pages[k] for k, p in enumerate(overlaid)}

        for page_index, item in zip(indices, items):
            if rasterized(item):
                single_bytes = self._bake_single_page_bytes(
                    page_index,
                    mode="rasterize",
                    raster_dpi=raster_dpi,
                    jpeg_quality=jpeg_quality,
                )
                writer.add_page(PdfReader(io.BytesIO(single_bytes)).pages[0])
            else:
                self._add_vector_page(writer, item, overlays.get(item.id))

        used = [self._reader(i) for i in dict.fromkeys(p.source_doc_id for p in items)]
        main = self._sources.get(self._main_doc_id or "")
        self._rebuild_form(writer, used + ([main.reader] if main else []))
        self._carry_layers(writer, used)
        self._copy_page_labels(writer, items)
        if len(items) == len(self.pages):  # extracted pages do not take the attachments along
            self._copy_attachments(writer)
        self._drop_removed_pages(writer)
        self._copy_metadata_and_outline(writer, items)
        if self.strip_metadata:
            writer.metadata = None
            for obj in writer._objects:
                if isinstance(obj, DictionaryObject):
                    for key in ("/Metadata", "/PieceInfo", "/LastModified"):
                        obj.pop(key, None)
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
        if password:
            writer.encrypt(password, algorithm="AES-256")
        buf = io.BytesIO()
        writer.write(buf)
        atomic_write_bytes(output_path, buf.getvalue())


CompressPreset = Literal["screen", "ebook", "balanced", "prepress"]

COMPRESS_PRESETS: dict[CompressPreset, tuple[str, int]] = {
    "screen": ("/screen", 96),
    "ebook": ("/ebook", 150),
    "balanced": ("/printer", 200),
    "prepress": ("/prepress", 300),
}


def compress_pdf_file(
    input_pdf: Path,
    output_pdf: Path,
    preset: CompressPreset = "ebook",
) -> tuple[int, int]:
    """Compress `input_pdf` into `output_pdf` using Ghostscript (with pypdf fallback).
    Returns (original_bytes, compressed_bytes)."""
    orig_size = input_pdf.stat().st_size
    gs = shutil.which("gs")

    if gs:
        gs_setting, dpi = COMPRESS_PRESETS.get(preset, ("/ebook", 150))
        cmd = [
            gs,
            "-dSAFER",
            "-sDEVICE=pdfwrite",
            "-dCompatibilityLevel=1.5",
            f"-dPDFSETTINGS={gs_setting}",
            "-dNOPAUSE",
            "-dQUIET",
            "-dBATCH",
            "-dDetectDuplicateImages=true",
            "-dCompressFonts=true",
            "-dSubsetFonts=true",
            "-dDownsampleColorImages=true",
            "-dDownsampleGrayImages=true",
            "-dDownsampleMonoImages=true",
            f"-dColorImageResolution={dpi}",
            f"-dGrayImageResolution={dpi}",
            f"-dMonoImageResolution={dpi}",
            f"-sOutputFile={output_pdf}",
            str(input_pdf),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0 or not output_pdf.exists():
            raise RuntimeError(
                tr("Errore Ghostscript durante la compressione:\n{value}").format(value=proc.stderr or proc.stdout)
            )
    else:
        reader = PdfReader(str(input_pdf))
        writer = PdfWriter()
        for page in reader.pages:
            p = writer.add_page(page)
            p.compress_content_streams()
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
        with open(output_pdf, "wb") as f:
            writer.write(f)

    new_size = output_pdf.stat().st_size
    return orig_size, new_size
