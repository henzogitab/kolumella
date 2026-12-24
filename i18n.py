# SPDX-License-Identifier: GPL-3.0-only
"""Language of the program. Texts are written in Italian in the source code: `tr` returns
the English version from strings_en.py when the program runs in English."""

from __future__ import annotations

from PyQt6.QtCore import QLibraryInfo, QLocale, QSettings, QTranslator

LANGUAGES = ("it", "en")


def saved_language() -> str:
    """"it", "en", or "" to follow the system."""
    value = QSettings("Kolumella", "Kolumella").value("language", "")
    return value if value in LANGUAGES else ""


def _system_language() -> str:
    first = next(iter(QLocale.system().uiLanguages()), "")
    return "it" if first.lower().startswith("it") else "en"


# Fixed while the program runs: a new choice applies from the next start
LANGUAGE = saved_language() or _system_language()

if LANGUAGE == "en":
    from strings_en import STRINGS
else:
    STRINGS = {}


def tr(text: str, context: str = "") -> str:
    """`context` tells apart equal Italian words with different translations."""
    return STRINGS.get(f"{context}:{text}" if context else text, text)


def install_qt_translation(app) -> None:
    """Texts written by Qt itself, such as Yes and No. Its own language is English."""
    if LANGUAGE == "en":
        return
    translator = QTranslator(app)
    folder = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    if translator.load(f"qtbase_{LANGUAGE}", folder):
        app.installTranslator(translator)
