# SPDX-License-Identifier: GPL-3.0-only
"""Visible part of a digital signature: the same drawing for the preview and the PDF."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass, replace
from datetime import datetime

import cairo

from i18n import tr
from pdf_engine import TextItem, _image_surface, _set_text_font, _text_layout

DEFAULT_SIZE = (210.0, 58.0)  # points


@dataclass
class StampSpec:
    """Content of the signature box: an image, the signer's data, or both."""

    text: str = ""
    image: bytes = b""  # PNG or JPEG

    def with_text(self, text: str) -> StampSpec:
        return replace(self, text=text)


def stamp_text(name: str, when: datetime | None) -> str:
    """Text of the signature box. Without a date it is a preview."""
    date = when.strftime(tr("%d/%m/%Y %H:%M")) if when else tr("gg/mm/aaaa oo:mm")
    name = name or tr("Nome del firmatario")
    return tr("Firmato digitalmente da:\n{name}\nData: {date}").format(name=name, date=date)


def _draw(ctx: cairo.Context, w: float, h: float, spec: StampSpec) -> None:
    """Draw the stamp in a w x h box, origin at the top left."""
    pad = min(5.0, w * 0.04, h * 0.1)
    x, room = pad, w - 2 * pad
    if spec.image:
        surface = _image_surface(spec.image)
        iw, ih = surface.get_width(), surface.get_height()
        area = room * 0.42 if spec.text else room
        k = min(area / iw, (h - 2 * pad) / ih)
        ctx.save()
        ctx.translate(x + (area - iw * k) / 2.0, (h - ih * k) / 2.0)
        ctx.scale(k, k)
        ctx.set_source_surface(surface, 0, 0)
        ctx.paint()
        ctx.restore()
        x += area + pad
        room -= area + pad
    if not spec.text or room <= 4:
        return
    # Largest size at which the text fits the box
    size = 12.0
    while True:
        item = TextItem(text=spec.text, size=size, width=room)
        lines, box = _text_layout(item)
        if box[3] <= h - 2 * pad or size <= 3.0:
            break
        size -= 0.25
    ctx.set_source_rgb(0.1, 0.1, 0.1)
    _set_text_font(ctx, item)
    top = max(pad, (h - box[3]) / 2.0)
    for row, lx, ly in lines:
        ctx.move_to(x + lx, top + ly)
        ctx.show_text(row)
    ctx.set_source_rgb(0.45, 0.5, 0.56)
    ctx.set_line_width(0.75)
    ctx.rectangle(1.0, 1.0, w - 2.0, h - 2.0)
    ctx.stroke()


def stamp_png(w: float, h: float, spec: StampSpec, scale: float = 2.5) -> bytes:
    surface = cairo.ImageSurface(
        cairo.FORMAT_ARGB32, max(1, round(w * scale)), max(1, round(h * scale))
    )
    ctx = cairo.Context(surface)
    ctx.scale(scale, scale)
    _draw(ctx, w, h, spec)
    buf = io.BytesIO()
    surface.write_to_png(buf)
    return buf.getvalue()


def stamp_pdf(raw_w: float, raw_h: float, page_rotation: int, spec: StampSpec) -> bytes:
    """One-page PDF of the size of the signature field. The field lives on the unrotated
    page: the drawing is turned the other way, so it looks upright to the reader."""
    buf = io.BytesIO()
    surface = cairo.PDFSurface(buf, raw_w, raw_h)
    ctx = cairo.Context(surface)
    rot = page_rotation % 360
    w, h = (raw_h, raw_w) if rot % 180 == 90 else (raw_w, raw_h)
    if rot == 90:
        ctx.translate(0, raw_h)
    elif rot == 180:
        ctx.translate(raw_w, raw_h)
    elif rot == 270:
        ctx.translate(raw_w, 0)
    ctx.rotate(-math.radians(rot))
    _draw(ctx, w, h, spec)
    surface.show_page()
    surface.finish()
    return buf.getvalue()
