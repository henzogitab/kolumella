# Kolumella

**English** · [Italiano](README.it.md)

Lightweight PDF editor for Linux. It works locally: documents are not sent to online services.

![Main window](docs/main-window.png)

## Features

- Reorder, rotate, crop, delete, extract and split pages
- Merge PDFs, images and documents
- Fill in forms, add text and images, page numbers and stamps
- Cover parts of a page (whiteout), as a vector layer or rasterized
- Search text, use bookmarks and links, show only text and vector content
- Compress, print, export as images, protect with a password
- Sign as PAdES (.pdf), CAdES (.p7m) or ASiC-S (.asics) with a smart card or PKCS#11 token,
  including dual-PIN cards, with card PIN + signature PIN (optional component)
- Visible signature with an image, placed anywhere on the page (PAdES only), and time stamps

As far as we know, it is the first open source app for Linux that creates CAdES signatures with
dual-PIN cards (card PIN + signature PIN).

![Signature dialog](docs/sign-dialog.png)

**Warning:** the "Layer on top" whiteout and cropping hide content, but do not remove it from the
file. For confidential data use "Rasterize".

## Requirements

From your distribution: Python 3, PyQt6, PyGObject, Poppler with its GLib interface, pycairo,
Pillow.

Optional: Ghostscript (better compression), LibreOffice and pandoc (document conversion).

## Installation

In the project folder, with [uv](https://docs.astral.sh/uv/):

```bash
uv venv --system-site-packages
uv pip install -r requirements.txt
bash install_local.sh
```

For digital signatures:

```bash
uv pip install -r requirements-firma.txt
```

Keep the folder where it is: the `kolumella` command starts the files inside it.

## Signing

Signature images and time stamping servers (TSA) are set up in File → Settings and chosen when
signing. Server passwords are not saved.

Kolumella recognizes certificates that declare themselves qualified for signatures (ETSI EN
319 412-5), with the key in a qualified device. The settings hold one default image for qualified
signatures and one for advanced ones, or a single one for all. This reads what the certificate
declares: it is not checked against the EU trusted lists.

## Languages

English and Italian. Kolumella follows the system language (English unless it is Italian), or the
one chosen in File → Settings. Texts are in Italian in the source code, inside `tr(...)`;
translations are in `strings_en.py`. The tests report missing ones.

## Tests

```bash
.venv/bin/python test_engine.py
```

The signature tests need the optional component. One of them also checks that Aruba Sign is
installed.

## License

Copyright (C) 2026 Enzo

Kolumella is free software, released under the GNU General Public License version 3
(`GPL-3.0-only`). It comes with no warranty. The full text is in the [LICENSE](LICENSE) file.

The libraries it uses keep their own licenses. Among them: PyQt6 (GPL-3.0), Poppler (GPL),
pypdf (BSD-3-Clause), pyHanko (MIT).
