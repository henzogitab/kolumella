#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Entry point for Kolumella."""

from __future__ import annotations

import sys
from pathlib import Path

from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication

from i18n import install_qt_translation
from main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Kolumella")
    app.setDesktopFileName("kolumella")

    install_qt_translation(app)

    icon_path = Path(__file__).resolve().parent / "kolumella.svg"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    initial_file = sys.argv[1] if len(sys.argv) > 1 else None
    win = MainWindow(initial_file=initial_file)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
