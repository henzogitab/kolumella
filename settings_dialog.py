# SPDX-License-Identifier: GPL-3.0-only
"""Settings: images for the visible signature and time stamping servers."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QUrl
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from file_utils import atomic_write_bytes
from i18n import LANGUAGE, saved_language, tr
from pdf_engine import IMAGE_EXTS, prepare_image
from ui_helpers import run_task, save_settings, settings

PREVIEW_SIZE = 210
BUILTIN_DIR = Path(__file__).resolve().parent / "timbri"

# --- Stored data ---


@dataclass
class StampImage:
    id: str
    name: str
    data: bytes


@dataclass
class TsaServer:
    name: str
    url: str
    needs_login: bool = False
    user: str = ""


def _images_dir() -> Path:
    return Path(settings().fileName()).parent / "firme"


def load_stamp_images() -> list[StampImage]:
    """Saved images. Missing files are skipped."""
    try:
        index = json.loads(str(settings().value("stampImages", "") or "[]"))
    except ValueError:
        return []
    out = []
    for entry in index:
        try:
            # The id becomes a file name: accept only what this program generates
            image_id = uuid.UUID(hex=entry["id"]).hex
            data = (_images_dir() / image_id).read_bytes()
            out.append(StampImage(image_id, str(entry["name"]), data))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


def save_stamp_images(images: list[StampImage]) -> None:
    """Store exactly these images: the others are deleted."""
    folder = _images_dir()
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)  # a scanned signature is for this user only
    keep = {i.id for i in images}
    for image in images:
        path = folder / image.id
        if not path.exists():
            atomic_write_bytes(path, image.data)
            os.chmod(path, 0o600)
    index = json.dumps([{"id": i.id, "name": i.name} for i in images], ensure_ascii=False)
    save_settings({"stampImages": index if images else None})
    for path in folder.iterdir():
        if path.is_file() and path.name not in keep:
            path.unlink(missing_ok=True)


def builtin_stamps() -> list[StampImage]:
    """Stamps that come with the program: qualified (FEQ) and advanced (FEA) signature,
    in both languages, the language of the program first."""
    names = {
        "feq_it": tr("Timbro FEQ (italiano)"),
        "fea_it": tr("Timbro FEA (italiano)"),
        "feq_en": tr("Timbro FEQ (inglese)"),
        "fea_en": tr("Timbro FEA (inglese)"),
    }
    out = []
    for id_ in sorted(names, key=lambda i: not i.endswith(LANGUAGE)):
        try:
            data = (BUILTIN_DIR / f"{id_}.png").read_bytes()
        except OSError:
            continue
        out.append(StampImage(id_, names[id_], data))
    return out


# The built-in stamps in the language of the program
DEFAULT_FEQ = f"feq_{LANGUAGE}"
DEFAULT_FEA = f"fea_{LANGUAGE}"


@dataclass
class StampDefaults:
    """Images proposed when signing, by id."""

    feq: str = DEFAULT_FEQ
    fea: str = DEFAULT_FEA
    every: str = ""  # when set, the same image for every signature

    def for_signature(self, qualified: bool) -> str:
        return self.every or (self.feq if qualified else self.fea)


# Saved as "feq" and "fea", the stamps in the program's language follow it when it changes
_FOLLOW_LANGUAGE = {"feq": DEFAULT_FEQ, "fea": DEFAULT_FEA}


def load_stamp_defaults() -> StampDefaults:
    s = settings()
    if s.value("stampAuto", "") == "false":  # earlier version: the first image was the default
        images = load_stamp_images()
        return StampDefaults(every=images[0].id if images else "")

    def saved(key: str, default: str) -> str:
        value = str(s.value(key, "") or default)
        return _FOLLOW_LANGUAGE.get(value, value)

    return StampDefaults(
        saved("stampDefaultFeq", "feq"), saved("stampDefaultFea", "fea"), saved("stampDefaultAll", "")
    )


def save_stamp_defaults(d: StampDefaults) -> None:
    short = {id_: name for name, id_ in _FOLLOW_LANGUAGE.items()}
    save_settings(
        {
            "stampDefaultFeq": short.get(d.feq, d.feq) or None,
            "stampDefaultFea": short.get(d.fea, d.fea) or None,
            "stampDefaultAll": short.get(d.every, d.every) or None,
            **dict.fromkeys(("stampAuto", "stampLanguage")),  # earlier version
        }
    )


def _flag(key: str) -> bool:
    return str(settings().value(key, "false")).lower() == "true"


def load_tsa_servers() -> list[TsaServer]:
    """Saved time stamping servers, the default one first."""
    s = settings()
    try:
        entries = json.loads(str(s.value("tsaServers", "") or "[]"))
        servers = [
            TsaServer(
                str(e["name"]), str(e["url"]), e.get("login") is True, str(e.get("user") or "")
            )
            for e in entries
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        servers = []
    if not servers:  # main and backup server of an earlier version
        for key in ("tsaUrl1", "tsaUrl2"):
            url = str(s.value(key, "") or "").strip()
            if url:
                name = QUrl(url).host() or url
                servers.append(
                    TsaServer(name, url, _flag("tsaLogin"), str(s.value("tsaUser", "") or ""))
                )
    return servers


def tsa_always() -> bool:
    """Whether the default server is already selected when signing."""
    return _flag("tsaAlways")


def save_tsa_servers(servers: list[TsaServer], always: bool) -> None:
    entries = [
        {"name": t.name, "url": t.url, "login": t.needs_login, "user": t.user} for t in servers
    ]
    save_settings(
        {
            "tsaServers": json.dumps(entries, ensure_ascii=False) if entries else None,
            "tsaAlways": "true" if always and entries else None,
            **dict.fromkeys(("tsaUrl1", "tsaUrl2", "tsaLogin", "tsaUser")),  # earlier version
        }
    )


def image_pixmap(data: bytes, width: int, height: int) -> QPixmap:
    """Preview on white, so dark ink on a transparent background shows in dark themes too."""
    src = QPixmap()
    src.loadFromData(data)
    canvas = QPixmap(width, height)
    canvas.fill(QColor(255, 255, 255))
    if not src.isNull():
        small = src.scaled(
            width - 8,
            height - 8,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        p = QPainter(canvas)
        p.drawPixmap((width - small.width()) // 2, (height - small.height()) // 2, small)
        p.end()
    return canvas


# --- Dialog ---


class TsaServerDialog(QDialog):
    """Name, address and optional login of one time stamping server."""

    def __init__(self, server: TsaServer | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Modifica TSU") if server else tr("Aggiungi TSU"))
        self.setMinimumWidth(500)
        server = server or TsaServer("", "")
        form = QFormLayout(self)
        self._form = form
        self.edit_name = QLineEdit(server.name)
        self.edit_name.setPlaceholderText(tr("es. Aruba, InfoCert…"))
        self.edit_url = QLineEdit(server.url)
        self.edit_url.setPlaceholderText(tr("es. https://tsa.esempio.it"))
        self.chk_login = QCheckBox(tr("Richiede nome utente e password"))
        self.chk_login.setChecked(server.needs_login)
        self.edit_user = QLineEdit(server.user)
        self.lbl_login = QLabel(
            tr("La password non viene salvata: Kolumella la chiede al momento della firma.")
        )
        self.lbl_login.setWordWrap(True)
        form.addRow(tr("Nome:"), self.edit_name)
        form.addRow(tr("Indirizzo:"), self.edit_url)
        form.addRow("", self.chk_login)
        form.addRow(tr("Nome utente:"), self.edit_user)
        form.addRow("", self.lbl_login)
        buttons = QDialogButtonBox()
        btn_test = buttons.addButton(tr("Prova"), QDialogButtonBox.ButtonRole.ActionRole)
        btn_test.clicked.connect(self._test)
        btn_test.setAutoDefault(False)
        self.btn_ok = buttons.addButton("OK", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_ok.setDefault(True)
        buttons.addButton(tr("Annulla"), QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._confirm)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.chk_login.toggled.connect(self._sync)
        self._sync()

    def _sync(self, *_args) -> None:
        for w in (self.edit_user, self.lbl_login):
            self._form.setRowVisible(w, self.chk_login.isChecked())
        self.layout().activate()
        self.resize(self.width(), self.minimumSizeHint().height())

    def server(self) -> TsaServer:
        url = self.edit_url.text().strip()
        login = self.chk_login.isChecked()
        return TsaServer(
            self.edit_name.text().strip() or QUrl(url).host(),
            url,
            login,
            self.edit_user.text().strip() if login else "",
        )

    def _problem(self) -> str:
        t = self.server()
        url = QUrl(t.url)
        if url.scheme().lower() not in ("http", "https") or not url.host():
            return tr("Scrivi un indirizzo valido, che inizi con http:// o https://.")
        if t.needs_login and not t.user:
            return tr("Scrivi il nome utente.")
        if t.needs_login and url.scheme().lower() != "https":
            return (
                tr("Con nome utente e password serve un indirizzo https://, "
                "altrimenti le credenziali viaggerebbero in chiaro.")
            )
        return ""

    def _confirm(self) -> None:
        problem = self._problem()
        if problem:
            QMessageBox.warning(self, self.windowTitle(), problem)
        else:
            self.accept()

    def _test(self) -> None:
        """Ask the server for a stamp on a sample value: no document is sent."""
        problem = self._problem()
        if problem:
            QMessageBox.warning(self, self.windowTitle(), problem)
            return
        t, password = self.server(), ""
        if t.needs_login:
            password, ok = QInputDialog.getText(
                self, tr("Marca temporale"), tr("Password del server:"), QLineEdit.EchoMode.Password
            )
            if not ok:
                return
        try:
            from signing import test_tsa

            result = run_task(
                self, tr("Contatto il server…"), lambda: test_tsa(t.url, t.user, password)
            )
        except ImportError:
            QMessageBox.information(
                self, tr("Marca temporale"), tr("Per la prova serve il componente opzionale per la firma.")
            )
        except Exception as e:
            QMessageBox.warning(self, tr("Marca temporale"), str(e) or type(e).__name__)
        else:
            QMessageBox.information(self, tr("Marca temporale"), tr("Il server funziona.\n\n{result}").format(result=result))


class SettingsDialog(QDialog):
    """Nothing is written until "Salva" is pressed."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Impostazioni"))
        self.setMinimumWidth(600)
        self._images = load_stamp_images()
        self._builtin = builtin_stamps()  # listed first; they cannot be renamed or deleted
        layout = QVBoxLayout(self)

        # Language
        row = QHBoxLayout()
        self.combo_lang = QComboBox()
        self.combo_lang.addItem(tr("Come il sistema"), "")
        self.combo_lang.addItem("Italiano", "it")
        self.combo_lang.addItem("English", "en")
        self.combo_lang.setCurrentIndex(self.combo_lang.findData(saved_language()))
        row.addWidget(QLabel(tr("Lingua:")))
        row.addWidget(self.combo_lang)
        row.addWidget(QLabel(tr("Cambia al prossimo avvio di Kolumella.")))
        row.addStretch()
        layout.addLayout(row)

        # Images
        grp_img = QGroupBox(tr("Immagini per la firma grafica"))
        gl = QVBoxLayout(grp_img)
        self.list_images = QListWidget()
        self.list_images.setIconSize(QSize(90, 42))
        self.list_images.setMinimumHeight(PREVIEW_SIZE)
        self.list_images.setSpacing(2)
        self.list_images.itemDoubleClicked.connect(lambda *_: self._rename())
        self.list_images.currentRowChanged.connect(self._sync)
        self.lbl_preview = QLabel()  # large enough to read the text of the stamps
        self.lbl_preview.setFixedSize(PREVIEW_SIZE, PREVIEW_SIZE)
        row = QHBoxLayout()
        row.addWidget(self.list_images, 1)
        row.addWidget(self.lbl_preview)
        gl.addLayout(row)
        row = QHBoxLayout()
        self.btn_add = QPushButton(tr("Aggiungi…"))
        self.btn_add.clicked.connect(self._add)
        self.btn_rename = QPushButton(tr("Rinomina…"))
        self.btn_rename.clicked.connect(self._rename)
        self.btn_remove = QPushButton(tr("Elimina"))
        self.btn_remove.clicked.connect(self._remove)
        for b in (self.btn_add, self.btn_rename, self.btn_remove):
            row.addWidget(b)
        row.addStretch()
        gl.addLayout(row)
        form = QFormLayout()
        self.rb_by_type = QRadioButton(tr("Immagine predefinita diversa per tipo di firma"))
        self.rb_every = QRadioButton(tr("Stessa immagine predefinita per tutte le firme"))
        self.combo_feq, self.combo_fea, self.combo_every = QComboBox(), QComboBox(), QComboBox()
        form.addRow(self.rb_by_type)
        form.addRow(tr("Firma qualificata (FEQ):"), self.combo_feq)
        form.addRow(tr("Firma avanzata (FEA):"), self.combo_fea)
        form.addRow(self.rb_every)
        form.addRow(tr("Tutte le firme:"), self.combo_every)
        for combo in (self.combo_feq, self.combo_fea, self.combo_every):
            combo.setIconSize(QSize(64, 28))
        gl.addLayout(form)
        defaults = load_stamp_defaults()
        (self.rb_every if defaults.every else self.rb_by_type).setChecked(True)
        self.rb_every.toggled.connect(self._sync)
        self._fill_default_combos(defaults)
        layout.addWidget(grp_img)

        # Time stamping
        self._servers = load_tsa_servers()
        grp_tsa = QGroupBox(tr("Marca temporale (TSU)"))
        tl = QVBoxLayout(grp_tsa)
        self.list_tsa = QListWidget()
        self.list_tsa.setMinimumHeight(76)
        self.list_tsa.itemDoubleClicked.connect(lambda *_: self._edit_tsa())
        self.list_tsa.currentRowChanged.connect(self._sync)
        tl.addWidget(self.list_tsa)
        row = QHBoxLayout()
        self.btn_tsa_add = QPushButton(tr("Aggiungi…"))
        self.btn_tsa_add.clicked.connect(self._add_tsa)
        self.btn_tsa_edit = QPushButton(tr("Modifica o prova…"))
        self.btn_tsa_edit.clicked.connect(self._edit_tsa)
        self.btn_tsa_default = QPushButton(tr("Imposta come predefinita"))
        self.btn_tsa_default.clicked.connect(self._default_tsa)
        self.btn_tsa_remove = QPushButton(tr("Elimina"))
        self.btn_tsa_remove.clicked.connect(self._remove_tsa)
        for b in (self.btn_tsa_add, self.btn_tsa_edit, self.btn_tsa_default, self.btn_tsa_remove):
            row.addWidget(b)
        row.addStretch()
        tl.addLayout(row)
        self.chk_always = QCheckBox(tr("Proponi già la TSU predefinita a ogni firma"))
        self.chk_always.setChecked(tsa_always())
        tl.addWidget(self.chk_always)
        layout.addWidget(grp_tsa)

        buttons = QDialogButtonBox()
        self.btn_save = buttons.addButton(tr("Salva"), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(tr("Annulla"), QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        self._show_images(0)
        self._show_tsa(0)

    def _sync(self, *_args) -> None:
        row = self.list_images.currentRow()
        shown = (self._builtin + self._images)[row : row + 1] if row >= 0 else []
        self.lbl_preview.setPixmap(
            image_pixmap(shown[0].data, PREVIEW_SIZE, PREVIEW_SIZE) if shown else QPixmap()
        )
        has = self._current_image() is not None
        self.btn_rename.setEnabled(has)
        self.btn_remove.setEnabled(has)
        every = self.rb_every.isChecked()
        self.combo_every.setEnabled(every)
        self.combo_feq.setEnabled(not every)
        self.combo_fea.setEnabled(not every)
        row = self.list_tsa.currentRow()
        has = 0 <= row < len(self._servers)
        self.btn_tsa_edit.setEnabled(has)
        self.btn_tsa_remove.setEnabled(has)
        self.btn_tsa_default.setEnabled(has and row > 0)
        self.chk_always.setEnabled(bool(self._servers))

    def _show_tsa(self, select: int) -> None:
        self.list_tsa.clear()
        for i, t in enumerate(self._servers):
            mark = tr("  (predefinita)") if i == 0 else ""
            self.list_tsa.addItem(f"{t.name}{mark}\n{t.url}")
        if self._servers:
            self.list_tsa.setCurrentRow(max(0, min(select, len(self._servers) - 1)))
        self._sync()

    def _add_tsa(self) -> None:
        dlg = TsaServerDialog(None, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._servers.append(dlg.server())
            self._show_tsa(len(self._servers) - 1)

    def _edit_tsa(self) -> None:
        row = self.list_tsa.currentRow()
        if 0 <= row < len(self._servers):
            dlg = TsaServerDialog(self._servers[row], self)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self._servers[row] = dlg.server()
                self._show_tsa(row)

    def _default_tsa(self) -> None:
        row = self.list_tsa.currentRow()
        if 0 < row < len(self._servers):
            self._servers.insert(0, self._servers.pop(row))
            self._show_tsa(0)

    def _remove_tsa(self) -> None:
        row = self.list_tsa.currentRow()
        if 0 <= row < len(self._servers):
            del self._servers[row]
            self._show_tsa(row)

    def _current_image(self) -> StampImage | None:
        """The user's own image selected in the list, if any."""
        row = self.list_images.currentRow() - len(self._builtin)
        return self._images[row] if 0 <= row < len(self._images) else None

    def _defaults(self) -> StampDefaults:
        return StampDefaults(
            self.combo_feq.currentData(),
            self.combo_fea.currentData(),
            self.combo_every.currentData() if self.rb_every.isChecked() else "",
        )

    def _fill_default_combos(self, chosen: StampDefaults) -> None:
        """List every image; a deleted one gives way to the built-in stamp."""
        every = chosen.every or self.combo_every.currentData() or DEFAULT_FEQ
        for combo, current, fallback in (
            (self.combo_feq, chosen.feq, DEFAULT_FEQ),
            (self.combo_fea, chosen.fea, DEFAULT_FEA),
            (self.combo_every, every, DEFAULT_FEQ),
        ):
            combo.clear()
            for image in self._builtin + self._images:
                combo.addItem(QIcon(image_pixmap(image.data, 64, 28)), image.name, image.id)
            index = combo.findData(current)
            combo.setCurrentIndex(index if index >= 0 else max(0, combo.findData(fallback)))

    def _show_images(self, select: int) -> None:
        self._fill_default_combos(self._defaults())
        self.list_images.clear()
        for image in self._builtin + self._images:
            item = QListWidgetItem(QIcon(image_pixmap(image.data, 90, 42)), image.name)
            self.list_images.addItem(item)
        self.list_images.setCurrentRow(max(0, min(select, self.list_images.count() - 1)))
        self._sync()

    def _ask_name(self, current: str) -> str:
        name, ok = QInputDialog.getText(self, tr("Nome dell'immagine"), tr("Nome:"), text=current)
        return name.strip() if ok else ""

    def _add(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            tr("Aggiungi immagini per la firma"),
            "",
            tr("Immagini (") + " ".join(f"*{e}" for e in sorted(IMAGE_EXTS)) + ")",
        )
        for path in paths:
            try:
                data = prepare_image(path)[0]
            except Exception as e:
                QMessageBox.critical(self, tr("Immagine non leggibile"), f"{Path(path).name}\n\n{e}")
                continue
            name = self._ask_name(Path(path).stem)
            if name:
                self._images.append(StampImage(uuid.uuid4().hex, name, data))
        self._show_images(self.list_images.count() + len(paths))

    def _rename(self) -> None:
        image = self._current_image()
        if image is not None:
            name = self._ask_name(image.name)
            if name:
                image.name = name
                self._show_images(self.list_images.currentRow())

    def _remove(self) -> None:
        image = self._current_image()
        if image is not None:
            self._images.remove(image)
            self._show_images(self.list_images.currentRow())

    def _save(self) -> None:
        try:
            save_stamp_images(self._images)
            save_stamp_defaults(self._defaults())
            save_settings({"language": self.combo_lang.currentData() or None})
            save_tsa_servers(self._servers, self.chk_always.isChecked())
        except OSError as e:
            QMessageBox.critical(self, tr("Impostazioni non salvate"), str(e))
            return
        self.accept()
