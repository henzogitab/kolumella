# SPDX-License-Identifier: GPL-3.0-only
"""Digital signature dialog for Kolumella (PAdES, CAdES and ASiC-S via PKCS#11, double PIN, Aruba Sign)."""

from __future__ import annotations


from PyQt6.QtCore import QSignalBlocker, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from i18n import tr
from settings_dialog import (
    DEFAULT_FEA,
    DEFAULT_FEQ,
    SettingsDialog,
    TsaServer,
    builtin_stamps,
    image_pixmap,
    load_stamp_defaults,
    load_stamp_images,
    load_tsa_servers,
    tsa_always,
)
from signing import (
    PKCS11CertInfo,
    PKCS11SlotInfo,
    Rect,
    SignConfig,
    SignFormat,
    StampPosition,
    detect_available_pkcs11_modules,
    explain_error,
    find_arubasign_binary,
    list_pkcs11_certificates,
    list_pkcs11_slots,
)
from stamp import StampSpec, stamp_text
from ui_helpers import busy


EMPTY_STAMP_MESSAGE = tr("Scegli un'immagine oppure mostra nome e data.")


class SignDialog(QDialog):
    """Digital signing via PKCS#11 (smart card or token) or launching Aruba Sign.

    The dialog can be closed to choose the signature box on the page and shown again:
    everything typed so far is kept until it is destroyed."""

    def __init__(
        self,
        total_pages: int,
        current_page: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Firma digitale"))
        self.setMinimumWidth(640)
        self._total_pages = total_pages
        self._current_page = max(0, current_page)
        self._slots: list[PKCS11SlotInfo] = []
        self._certs: list[PKCS11CertInfo] = []
        self._action_choice: str = ""  # "pkcs11" | "arubasign" | "place"
        self._custom_box: tuple[int, Rect] | None = None  # page index, box chosen on the page
        self._image: bytes = b""
        self._image_chosen = False  # picked by hand: the certificate no longer changes it

        self._build_ui()
        self._refresh_slots(silent=True)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # --- 1. PKCS#11 Smart Card / Token ---
        grp_card = QGroupBox(tr("Tessera o token USB"))
        form = QFormLayout(grp_card)
        form.setSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self._card_form = form

        # PKCS#11 library selector
        row_lib = QHBoxLayout()
        self.combo_lib = QComboBox()
        self.combo_lib.setEditable(True)
        for name, path in detect_available_pkcs11_modules():
            self.combo_lib.addItem(f"{name}  [{path}]", path)
        self.combo_lib.setCurrentIndex(0)
        self.combo_lib.lineEdit().setCursorPosition(0)
        btn_browse_lib = QPushButton(tr("Sfoglia..."))
        btn_browse_lib.clicked.connect(self._browse_lib)
        btn_detect = QPushButton(tr("Rileva lettori"))
        btn_detect.clicked.connect(lambda: self._refresh_slots(silent=False))
        row_lib.addWidget(self.combo_lib, 1)
        row_lib.addWidget(btn_browse_lib)
        row_lib.addWidget(btn_detect)
        form.addRow("Driver:", row_lib)

        # Slot selector
        self.combo_slot = QComboBox()
        form.addRow(tr("Lettore / Slot:"), self.combo_slot)

        # Card PIN + Read Certs button
        row_pin1 = QHBoxLayout()
        self.edit_card_pin = QLineEdit()
        self.edit_card_pin.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_card_pin.setPlaceholderText(tr("PIN della scheda"))
        self.edit_card_pin.returnPressed.connect(self._load_certificates)
        btn_read_certs = QPushButton(tr("Leggi certificati"))
        btn_read_certs.clicked.connect(self._load_certificates)
        row_pin1.addWidget(self.edit_card_pin, 1)
        row_pin1.addWidget(btn_read_certs)
        form.addRow(tr("PIN Carta:"), row_pin1)

        # Certificate selector: the list opens as wide as its longest entry, and the
        # details of the chosen one are written in full below
        self.combo_cert = QComboBox()
        self.combo_cert.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.combo_cert.setMinimumContentsLength(30)
        self.combo_cert.currentIndexChanged.connect(self._on_cert_changed)
        form.addRow(tr("Certificato:"), self.combo_cert)
        self.lbl_cert = QLabel()
        self.lbl_cert.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_cert.setWordWrap(True)
        self.lbl_cert.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("", self.lbl_cert)

        # Second PIN: a box of its own, shown only when the certificates are known
        self.box_sign_pin = QWidget()
        self.box_sign_pin.setObjectName("signPinBox")
        self.box_sign_pin.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        pin_lay = QVBoxLayout(self.box_sign_pin)
        pin_lay.setContentsMargins(10, 8, 10, 10)
        self.lbl_pin_hint = QLabel()
        self.lbl_pin_hint.setWordWrap(True)
        self.edit_sign_pin = QLineEdit()
        self.edit_sign_pin.setEchoMode(QLineEdit.EchoMode.Password)
        pin_lay.addWidget(self.lbl_pin_hint)
        pin_lay.addWidget(self.edit_sign_pin)
        form.addRow(tr("PIN Firma:"), self.box_sign_pin)
        form.setRowVisible(self.lbl_cert, False)
        form.setRowVisible(self.box_sign_pin, False)

        layout.addWidget(grp_card)

        # --- 2. Format ---
        grp_format = QGroupBox(tr("Tipo di firma"))
        fl = QVBoxLayout(grp_format)
        self.rb_pades = QRadioButton(tr("PAdES: il risultato resta un PDF, apribile da tutti (.pdf)"))
        self.rb_cades = QRadioButton(tr("CAdES: il PDF viene chiuso in una busta firmata (.p7m)"))
        self.rb_asics = QRadioButton(
            tr("ASiC-S: il PDF e la firma, separati, in un unico contenitore (.asics)")
        )
        self.rb_pades.setChecked(True)
        fl.addWidget(self.rb_pades)
        fl.addWidget(self.rb_cades)
        fl.addWidget(self.rb_asics)
        layout.addWidget(grp_format)

        # --- 3. Visible box (PAdES only) ---
        self.grp_visible = QGroupBox(tr("Firma grafica sulla pagina"))
        self.grp_visible.setCheckable(True)
        self.grp_visible.setChecked(False)
        gl = QVBoxLayout(self.grp_visible)
        gl.setContentsMargins(9, 4, 9, 4)
        self.visible_body = QWidget()
        vf = QFormLayout(self.visible_body)
        vf.setContentsMargins(0, 4, 0, 4)
        gl.addWidget(self.visible_body)

        row_vis = QHBoxLayout()
        self.combo_vis_page = QComboBox()
        self.combo_vis_page.addItem(tr("Ultima pagina (pag. {page})").format(page=max(1, self._total_pages)), -1)
        self.combo_vis_page.addItem(tr("Prima pagina (pag. 1)"), 0)
        self.combo_vis_page.addItem(
            tr("Pagina corrente (pag. {page})").format(page=self._current_page + 1), self._current_page
        )
        self.combo_vis_pos = QComboBox()
        self.combo_vis_pos.addItem(tr("In basso a destra"), "bottom_right")
        self.combo_vis_pos.addItem(tr("In basso a sinistra"), "bottom_left")
        self.combo_vis_pos.addItem(tr("In alto a destra"), "top_right")
        self.combo_vis_pos.addItem(tr("In alto a sinistra"), "top_left")
        self.lbl_custom = QLabel()
        self.btn_place = QPushButton(tr("Scegli sulla pagina…"))
        self.btn_place.setToolTip(tr("Disegna, sposta e ridimensiona il riquadro direttamente sul PDF"))
        self.btn_place.clicked.connect(self._choose_place)
        self.btn_unplace = QPushButton(tr("Annulla scelta"))
        self.btn_unplace.clicked.connect(lambda: self.set_custom_box(None))
        for w in (self.combo_vis_page, self.combo_vis_pos, self.lbl_custom):
            row_vis.addWidget(w, 1)
        row_vis.addWidget(self.btn_place)
        row_vis.addWidget(self.btn_unplace)
        vf.addRow(tr("Posizione:"), row_vis)

        row_img = QHBoxLayout()
        self.combo_image = QComboBox()
        self.combo_image.currentIndexChanged.connect(self._on_image_changed)
        self.combo_image.activated.connect(self._on_image_picked)
        self.lbl_image = QLabel()
        btn_images = QPushButton(tr("Gestisci…"))
        btn_images.setToolTip(tr("Aggiungi, rinomina o elimina le immagini nelle impostazioni"))
        btn_images.clicked.connect(self._open_settings)
        row_img.addWidget(self.combo_image, 1)
        row_img.addWidget(self.lbl_image)
        row_img.addWidget(btn_images)
        vf.addRow(tr("Immagine:"), row_img)

        self.chk_text = QCheckBox(tr("Mostra nome del firmatario e data"))
        self.chk_text.setChecked(True)
        vf.addRow("", self.chk_text)
        layout.addWidget(self.grp_visible)

        # --- 4. Optional details ---
        self.grp_opts = QGroupBox(tr("Altri dettagli (facoltativi)"))
        of = QFormLayout(self.grp_opts)
        self._opts_form = of
        self.row_meta = QWidget()
        row_meta = QHBoxLayout(self.row_meta)
        row_meta.setContentsMargins(0, 0, 0, 0)
        self.edit_reason = QLineEdit()
        self.edit_reason.setPlaceholderText(tr("Motivo (es. Approvazione)"))
        self.edit_location = QLineEdit()
        self.edit_location.setPlaceholderText(tr("Luogo (es. Roma)"))
        row_meta.addWidget(self.edit_reason)
        row_meta.addWidget(self.edit_location)
        of.addRow(tr("Motivo / Luogo:"), self.row_meta)

        row_tsa = QHBoxLayout()
        self.combo_tsa = QComboBox()
        self.combo_tsa.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        btn_tsa = QPushButton(tr("Gestisci…"))
        btn_tsa.setToolTip(tr("Aggiungi, modifica o prova le TSU nelle impostazioni"))
        btn_tsa.clicked.connect(self._open_settings)
        row_tsa.addWidget(self.combo_tsa, 1)
        row_tsa.addWidget(btn_tsa)
        of.addRow(tr("Marca temporale:"), row_tsa)
        self.edit_tsa_pass = QLineEdit()
        self.edit_tsa_pass.setEchoMode(QLineEdit.EchoMode.Password)
        of.addRow(tr("Password server:"), self.edit_tsa_pass)
        layout.addWidget(self.grp_opts)

        # --- 5. Bottom Action Buttons ---
        row_actions = QHBoxLayout()

        self.btn_aruba = QPushButton(tr("Invia ad Aruba Sign (Firma remota)"))
        self.btn_aruba.setToolTip(tr("Apre il PDF corrente in Aruba Sign per la firma remota con OTP"))
        self.btn_aruba.setEnabled(find_arubasign_binary() is not None)
        self.btn_aruba.clicked.connect(self._choose_aruba)
        self.btn_aruba.setAutoDefault(False)
        row_actions.addWidget(self.btn_aruba)

        row_actions.addStretch()

        btn_cancel = QPushButton(tr("Annulla"))
        btn_cancel.clicked.connect(self.reject)
        row_actions.addWidget(btn_cancel)

        self.btn_sign = QPushButton(tr("Firma e salva…"))
        self.btn_sign.setMinimumHeight(34)
        self.btn_sign.setStyleSheet(
            "QPushButton { background-color: #1976d2; color: white; font-weight: bold; padding: 4px 14px; border-radius: 5px; }"
            "QPushButton:hover { background-color: #1e88e5; }"
        )
        self.btn_sign.clicked.connect(self._choose_pkcs11)
        row_actions.addWidget(self.btn_sign)

        layout.addLayout(row_actions)
        # Enter in the PIN field reads the certificates: no button may react to it as well
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)

        self.grp_visible.toggled.connect(self._sync_options)
        self.rb_pades.toggled.connect(self._sync_options)
        self.combo_tsa.currentIndexChanged.connect(self._sync_options)
        # A password typed for one server must never reach another one
        self.combo_tsa.currentIndexChanged.connect(lambda *_: self.edit_tsa_pass.clear())
        self._load_preferences()
        if tsa_always() and self.combo_tsa.count() > 1:
            self.combo_tsa.setCurrentIndex(1)  # the default server

    # --- Options shown only when they matter ---

    def _sync_options(self, *_args) -> None:
        pades = self.rb_pades.isChecked()
        self.grp_visible.setEnabled(pades)
        self.grp_visible.setTitle(
            tr("Firma grafica sulla pagina")
            if pades
            else tr("Firma grafica sulla pagina (solo con PAdES)")
        )
        self.visible_body.setVisible(self.grp_visible.isChecked() and pades)
        custom = self._custom_box is not None
        for w in (self.combo_vis_page, self.combo_vis_pos):
            w.setVisible(not custom)
        for w in (self.lbl_custom, self.btn_unplace):
            w.setVisible(custom)
        self.btn_place.setText(tr("Cambia…") if custom else tr("Scegli sulla pagina…"))
        self._opts_form.setRowVisible(self.row_meta, pades)
        tsa: TsaServer | None = self.combo_tsa.currentData()
        self.combo_tsa.setToolTip(tsa.url if tsa is not None else "")
        self._opts_form.setRowVisible(self.edit_tsa_pass, tsa is not None and tsa.needs_login)
        if tsa is not None and tsa.needs_login:
            self.edit_tsa_pass.setPlaceholderText(tr("Password di {user} per {name}").format(user=tsa.user, name=tsa.name))
        self._fit_height()

    def _fit_height(self) -> None:
        self.layout().activate()
        needed = self.layout().totalHeightForWidth(self.width())  # wrapped texts
        self.resize(self.width(), max(needed, self.minimumSizeHint().height()))

    def set_custom_box(self, box: tuple[int, Rect] | None) -> None:
        self._custom_box = box
        if box is not None:
            self.lbl_custom.setText(tr("Riquadro scelto a pagina {page}").format(page=box[0] + 1))
        self._sync_options()

    def custom_box(self) -> tuple[int, Rect] | None:
        return self._custom_box

    def _choose_place(self) -> None:
        if not self._image and not self.chk_text.isChecked():
            QMessageBox.warning(self, tr("Firma grafica vuota"), EMPTY_STAMP_MESSAGE)
            return
        self._action_choice = "place"
        self.accept()

    def _load_preferences(self) -> None:
        """Images and time stamping servers, as saved in the settings."""
        current = self.combo_image.currentData()
        with QSignalBlocker(self.combo_image):
            self.combo_image.clear()
            images = builtin_stamps() + load_stamp_images()
            for image in images:
                self.combo_image.addItem(image.name, image)
            self.combo_image.addItem(tr("Nessuna immagine"), None)
            ids = [i.id for i in images]
            if self._image_chosen and current is None:
                self.combo_image.setCurrentIndex(len(images))
            elif self._image_chosen and current.id in ids:
                self.combo_image.setCurrentIndex(ids.index(current.id))
            else:
                self._image_chosen = False
                self.combo_image.setCurrentIndex(self._default_image_index())
        chosen: TsaServer | None = self.combo_tsa.currentData()
        with QSignalBlocker(self.combo_tsa):
            self.combo_tsa.clear()
            servers = load_tsa_servers()
            none = tr("Nessuna") if servers else tr("Nessuna (non ci sono TSU impostate)")
            self.combo_tsa.addItem(none, None)
            for t in servers:
                self.combo_tsa.addItem(t.name, t)
            urls = [t.url for t in servers]
            if chosen is not None and chosen.url in urls:
                self.combo_tsa.setCurrentIndex(urls.index(chosen.url) + 1)
        self._on_image_changed()

    def _open_settings(self) -> None:
        before = self.combo_tsa.count()
        if SettingsDialog(self).exec() == QDialog.DialogCode.Accepted:
            self._load_preferences()
            if before == 1 and self.combo_tsa.count() == 2:
                self.combo_tsa.setCurrentIndex(1)  # the only one, just added

    def _default_image_index(self) -> int:
        """The user's default for this kind of signature."""
        cert: PKCS11CertInfo | None = self.combo_cert.currentData()
        qualified = cert is not None and cert.makes_qualified_signature
        wanted = load_stamp_defaults().for_signature(qualified)
        images = [self.combo_image.itemData(i) for i in range(self.combo_image.count())]
        ids = [i.id if i is not None else "" for i in images]
        for id_ in (wanted, DEFAULT_FEQ if qualified else DEFAULT_FEA):
            if id_ in ids:
                return ids.index(id_)
        return len(ids) - 1

    def _on_image_picked(self, *_args) -> None:
        self._image_chosen = True

    def _on_image_changed(self, *_args) -> None:
        image = self.combo_image.currentData()
        self._image = image.data if image is not None else b""
        self.lbl_image.setVisible(image is not None)
        if image is not None:
            self.lbl_image.setPixmap(image_pixmap(image.data, 120, 40))
        self._sync_options()

    def stamp_spec(self) -> StampSpec:
        """What the box shows. The final text is written again when signing."""
        text = ""
        if self.chk_text.isChecked():
            cert: PKCS11CertInfo | None = self.combo_cert.currentData()
            text = stamp_text(cert.subject_cn if cert is not None else "", None)
        return StampSpec(text=text, image=self._image)

    # --- Helpers ---

    def _current_lib_path(self) -> str:
        idx = self.combo_lib.currentIndex()
        text = self.combo_lib.currentText().strip()
        if idx >= 0 and self.combo_lib.itemText(idx) == text:
            data = self.combo_lib.itemData(idx)
            if data:
                return str(data)
        return text

    def _browse_lib(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("Seleziona libreria PKCS#11 (.so)"), "/usr/lib", tr("Librerie (*.so*);;Tutti i file (*)")
        )
        if path:
            self.combo_lib.setEditText(path)
            self._refresh_slots(silent=False)

    def _refresh_slots(self, silent: bool = False) -> None:
        self.combo_slot.clear()
        self._slots.clear()
        lib_path = self._current_lib_path()
        try:
            self._slots = list_pkcs11_slots(lib_path)
        except Exception as e:
            if not silent:
                QMessageBox.warning(self, tr("Lettori PKCS#11"), explain_error(e))
            self.combo_slot.addItem(tr("(Nessun lettore/tessera rilevato)"))
            return

        if not self._slots:
            self.combo_slot.addItem(tr("(Nessuna tessera inserita nel lettore)"))
            if not silent:
                QMessageBox.information(
                    self,
                    tr("Nessuna tessera rilevata"),
                    tr("Inserisci la tessera nel lettore e clicca 'Rileva lettori'."),
                )
            return

        for s in self._slots:
            self.combo_slot.addItem(
                f"Slot {s.slot_index}: {s.token_label} — {s.description}",
                s.slot_index,
            )

    def _load_certificates(self) -> None:
        if not self._slots:
            self._refresh_slots(silent=False)
            if not self._slots:
                return
        pin = self.edit_card_pin.text()
        if not pin:
            QMessageBox.warning(self, tr("PIN Carta mancante"), tr("Inserisci il PIN Carta prima di leggere i certificati."))
            self.edit_card_pin.setFocus()
            return

        lib_path = self._current_lib_path()
        slot_idx = int(self.combo_slot.currentData() or 0)
        try:
            with busy():
                self._certs = list_pkcs11_certificates(lib_path, slot_idx, pin)
        except Exception as e:
            if type(e).__name__.startswith("Pin"):
                self.edit_card_pin.clear()  # never send a wrong PIN twice: the card would lock
            QMessageBox.critical(self, tr("Errore lettura certificati"), explain_error(e))
            return

        self.combo_cert.clear()
        if not self._certs:
            QMessageBox.information(self, tr("Certificati"), tr("Nessun certificato di firma trovato su questo slot."))
            return

        for c in self._certs:
            if not c.for_signature:
                use = tr("Altro uso (es. autenticazione)")
            elif c.qualified:
                use = tr("Firma qualificata") if c.qualified_device else tr("Firma, certificato qualificato")
            else:
                use = tr("Firma non qualificata")
            tag = f" [{c.label}]" if c.label else ""
            state = tr("SCADUTO") if c.expired else tr("scade")
            self.combo_cert.addItem(f"{use}{tag} · {c.subject_cn} · {state} {c.not_after}", c)
        view = self.combo_cert.view()
        view.setTextElideMode(Qt.TextElideMode.ElideNone)
        fm = self.combo_cert.fontMetrics()
        texts = [self.combo_cert.itemText(i) for i in range(self.combo_cert.count())]
        needed = max(fm.horizontalAdvance(t) for t in texts) + 48  # check mark and margins
        room = self.screen().availableGeometry().width() - 80
        view.setMinimumWidth(min(needed, room))
        self._on_cert_changed()

    def _on_cert_changed(self) -> None:
        cert: PKCS11CertInfo | None = self.combo_cert.currentData()
        if not self._image_chosen:
            self.combo_image.setCurrentIndex(self._default_image_index())
        self._card_form.setRowVisible(self.lbl_cert, cert is not None)
        self._card_form.setRowVisible(self.box_sign_pin, cert is not None)
        if cert is None:
            self._fit_height()
            return
        self.combo_cert.setToolTip(self.combo_cert.currentText())
        self.lbl_cert.setText(
            tr("Intestatario: {subject_cn}\nRilasciato da: {issuer_cn}\n").format(subject_cn=cert.subject_cn, issuer_cn=cert.issuer_cn)
            + (tr("SCADUTO il {not_after}").format(not_after=cert.not_after) if cert.expired else tr("Scade il {not_after}").format(not_after=cert.not_after))
            + tr("\nTipo: {level} (secondo quanto dichiara il certificato)").format(level=cert.level)
            + ("" if cert.for_signature else tr("\nNon risulta destinato alla firma di documenti."))
        )
        if cert.needs_second_pin:
            self.lbl_pin_hint.setText(
                tr("<b>Serve anche il PIN Firma</b>: è il secondo PIN della tessera, "
                "diverso dal PIN Carta.")
            )
            self.edit_sign_pin.setPlaceholderText(tr("PIN Firma"))
            self.box_sign_pin.setStyleSheet(
                "#signPinBox { background-color: #fff3cd; border: 2px solid #d97706;"
                " border-radius: 6px; } #signPinBox QLabel { color: #5c3d00; }"
            )
            self.edit_sign_pin.setFocus()
        else:
            self.lbl_pin_hint.setText(tr("Per questo certificato di solito basta il PIN Carta."))
            self.edit_sign_pin.setPlaceholderText(tr("Lascia vuoto, salvo tessere con doppio PIN"))
            self.box_sign_pin.setStyleSheet("")
        self._fit_height()

    def _choose_aruba(self) -> None:
        self._action_choice = "arubasign"
        self.accept()

    def _choose_pkcs11(self) -> None:
        if not self._slots:
            self._refresh_slots(silent=False)
            if not self._slots:
                return
        if not self.edit_card_pin.text():
            QMessageBox.warning(self, tr("PIN Carta mancante"), tr("Inserisci il PIN Carta."))
            self.edit_card_pin.setFocus()
            return
        if not self._certs:
            self._load_certificates()
            if not self._certs:
                return
        cert: PKCS11CertInfo | None = self.combo_cert.currentData()
        if cert is not None and cert.requires_sign_pin and not self.edit_sign_pin.text():
            QMessageBox.warning(
                self,
                tr("PIN Firma richiesto"),
                tr("Il certificato selezionato ({value}) richiede il PIN Firma.").format(value=cert.label or cert.subject_cn),
            )
            self.edit_sign_pin.setFocus()
            return
        tsa: TsaServer | None = self.combo_tsa.currentData()
        if tsa is not None and tsa.needs_login and not self.edit_tsa_pass.text():
            QMessageBox.warning(
                self, tr("Password mancante"), tr("Inserisci la password del server di marca temporale.")
            )
            self.edit_tsa_pass.setFocus()
            return
        if (
            self.rb_pades.isChecked()
            and self.grp_visible.isChecked()
            and not self._image
            and not self.chk_text.isChecked()
        ):
            QMessageBox.warning(self, tr("Firma grafica vuota"), EMPTY_STAMP_MESSAGE)
            return

        self._action_choice = "pkcs11"
        self.accept()

    def forget_pins(self) -> None:
        self.edit_card_pin.clear()
        self.edit_sign_pin.clear()
        self.edit_tsa_pass.clear()

    def action_choice(self) -> str:
        return self._action_choice

    def build_sign_config(self) -> SignConfig:
        cert: PKCS11CertInfo = self.combo_cert.currentData()
        pos: StampPosition = self.combo_vis_pos.currentData()
        page, rect = self._custom_box or (int(self.combo_vis_page.currentData()), None)
        pades = self.rb_pades.isChecked()
        other: SignFormat = "cades" if self.rb_cades.isChecked() else "asics"
        tsa: TsaServer | None = self.combo_tsa.currentData()
        login = tsa is not None and tsa.needs_login
        return SignConfig(
            pkcs11_lib=self._current_lib_path(),
            slot_index=int(self.combo_slot.currentData() or 0),
            cert_label=cert.label,
            cert_id=cert.cert_id,
            card_pin=self.edit_card_pin.text(),
            sign_pin=self.edit_sign_pin.text(),
            reason=self.edit_reason.text(),
            location=self.edit_location.text(),
            visible=self.grp_visible.isChecked() and pades,
            visible_page=page,
            visible_rect=rect,
            stamp=self.stamp_spec(),
            format="pades" if pades else other,
            visible_position=pos,
            tsa_url=tsa.url if tsa is not None else "",
            tsa_user=tsa.user if login else "",
            tsa_password=self.edit_tsa_pass.text() if login else "",
        )
