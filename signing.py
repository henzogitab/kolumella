# SPDX-License-Identifier: GPL-3.0-only
"""Digital signature support (PAdES, CAdES and ASiC-S via pyHanko + PKCS#11, TSA, Aruba Sign launcher)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from asn1crypto import x509 as asn1_x509
from pyhanko.sign.ades.qualified_asn1 import QcStatements
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.sign import fields as ph_fields
from pyhanko.sign import signers as ph_signers
from pyhanko.sign.fields import SigSeedSubFilter
from pyhanko.pdf_utils import layout as ph_layout
from pyhanko.sign.signers.pdf_cms import PdfCMSSignedAttributes
from pyhanko.sign.timestamps import HTTPTimeStamper, TimestampRequestError
from pyhanko.stamp import StaticStampStyle

from file_utils import atomic_write_bytes
from i18n import tr
from pdf_engine import display_to_source
from stamp import DEFAULT_SIZE, StampSpec, stamp_pdf, stamp_text


DEFAULT_PKCS11_MODULES: list[tuple[str, str]] = [
    (tr("Bit4id (tessere con doppio PIN / ArubaSign)"), "/opt/arubasign/asp/lin-x64/driver/libbit4xpki.so"),
    (tr("OpenSC (TS-CNS / generico)"), "/usr/lib/opensc-pkcs11.so"),
]

SignFormat = Literal["pades", "cades", "asics"]
StampPosition = Literal["bottom_right", "bottom_left", "top_right", "top_left"]
Rect = tuple[float, float, float, float]  # x1, y1, x2, y2 in 0..1 of the page as seen, top-down


@dataclass
class PKCS11SlotInfo:
    slot_index: int
    slot_id: int
    description: str
    token_label: str
    manufacturer: str


@dataclass
class PKCS11CertInfo:
    label: str
    cert_id: bytes
    subject_cn: str
    issuer_cn: str
    not_after: str
    requires_sign_pin: bool  # True if matching private key has CKA_ALWAYS_AUTHENTICATE
    for_signature: bool = False  # key usage "non repudiation": meant for signing documents
    expired: bool = False
    qualified: bool = False  # declares itself an EU qualified certificate for signatures
    qualified_device: bool = False  # and that its key lives in a qualified device

    @property
    def makes_qualified_signature(self) -> bool:
        return self.qualified and self.qualified_device and not self.expired

    @property
    def level(self) -> str:
        if not self.qualified:
            return tr("non qualificato")
        return tr("firma qualificata") if self.qualified_device else tr("qualificato, dispositivo non dichiarato")

    @property
    def needs_second_pin(self) -> bool:
        return self.requires_sign_pin or self.label.upper() == "DS0"


@dataclass
class SignConfig:
    pkcs11_lib: str
    slot_index: int
    cert_label: str
    cert_id: bytes | None
    card_pin: str
    sign_pin: str = ""  # Optional second PIN (PIN Firma of dual-PIN cards / CKA_ALWAYS_AUTHENTICATE)
    reason: str = ""
    location: str = ""
    visible: bool = False
    visible_page: int = -1  # 0-based page index, or -1 for last page
    visible_position: StampPosition = "bottom_right"
    visible_rect: Rect | None = None  # box chosen on the page, instead of a preset position
    stamp: StampSpec | None = None  # None: signer's name and date
    format: SignFormat = "pades"  # signed PDF, .p7m envelope or .asics container
    data_name: str = "documento.pdf"  # name of the PDF inside the .asics container
    tsa_url: str = ""
    tsa_user: str = ""
    tsa_password: str = ""


def explain_error(e: BaseException) -> str:
    """Readable message: PKCS#11 errors usually have no text of their own."""
    messages = {
        "PinIncorrect": tr("PIN errato.\n\nAttenzione: dopo pochi tentativi sbagliati la tessera si blocca."),
        "PinLocked": tr("Il PIN è bloccato. Va sbloccato con il PUK, usando il software della tessera."),
        "PinLenRange": tr("Il PIN ha una lunghezza non valida."),
        "PinInvalid": tr("Il PIN contiene caratteri non validi."),
        "TokenNotPresent": tr("Tessera non trovata nel lettore."),
        "DeviceRemoved": tr("La tessera o il lettore sono stati rimossi."),
        "UserNotLoggedIn": tr("La tessera non ha accettato l'accesso: controlla PIN Carta e PIN Firma."),
    }
    return messages.get(type(e).__name__) or str(e) or type(e).__name__


def detect_available_pkcs11_modules() -> list[tuple[str, str]]:
    """Return preset PKCS#11 libraries in preferred order (Bit4id first, then OpenSC)."""
    return list(DEFAULT_PKCS11_MODULES)


def find_arubasign_binary() -> str | None:
    for candidate in (
        "/opt/arubasign/app/lin-x64/ArubaSign",
        "/usr/bin/arubasign",
        "/opt/arubasign/arubasign",
    ):
        if Path(candidate).exists():
            return candidate
    return shutil.which("arubasign")


_ARUBA_TMP_PREFIX = "kolumella-aruba-"


def make_aruba_temp_path(stem: str) -> Path:
    """Path for a working copy inside a new folder that only the current user can read."""
    _cleanup_old_aruba_copies()
    return Path(tempfile.mkdtemp(prefix=_ARUBA_TMP_PREFIX)) / f"Kolumella_{stem}.pdf"


def _cleanup_old_aruba_copies(max_age_s: float = 24 * 3600) -> None:
    """Delete our working copies older than a day. Folders where Aruba Sign has
    left other files (such as the signed PDF) are never touched."""
    for folder in Path(tempfile.gettempdir()).glob(f"{_ARUBA_TMP_PREFIX}*"):
        try:
            st = folder.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                continue
            files = list(folder.iterdir())
            if len(files) > 1 or any(not f.name.startswith("Kolumella_") for f in files):
                continue
            if time.time() - max([st.st_mtime, *(f.lstat().st_mtime for f in files)]) < max_age_s:
                continue
            for f in files:
                f.unlink()
            folder.rmdir()
        except OSError:
            continue


def _electron_sandbox_available(binary: str) -> bool:
    """True if Electron can use its sandbox (setuid helper or user namespaces)."""
    try:
        st = (Path(binary).parent / "chrome-sandbox").stat()
        if st.st_uid == 0 and st.st_mode & stat.S_ISUID:
            return True
    except OSError:
        pass

    def read(name: str, default: str) -> str:
        try:
            return Path(name).read_text().strip()
        except OSError:
            return default

    return (
        read("/proc/sys/kernel/unprivileged_userns_clone", "1") == "1"
        and read("/proc/sys/user/max_user_namespaces", "0") != "0"
        and read("/proc/sys/kernel/apparmor_restrict_unprivileged_userns", "0") == "0"
    )


def _start_detached(cmd: list[str]) -> subprocess.Popen:
    return subprocess.Popen(
        cmd,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def launch_arubasign(pdf_path: Path) -> None:
    """Open the given PDF directly in Aruba Sign's signature flow (-s)."""
    binary = find_arubasign_binary()
    if not binary:
        raise FileNotFoundError(
            tr("Aruba Sign non trovato nel sistema (/opt/arubasign/app/lin-x64/ArubaSign).")
        )
    resolved = str(pdf_path.resolve())
    if binary.endswith("/ArubaSign"):
        # Invoke Electron binary directly to avoid arubasign.bat breaking paths with spaces
        if _electron_sandbox_available(binary):
            proc = _start_detached([binary, "-s", resolved])
            try:
                if proc.wait(timeout=2) == 0:
                    return  # handed over to an Aruba Sign window that was already open
            except subprocess.TimeoutExpired:
                return  # still running: it started correctly
        # The sandbox is not usable on this system: without this flag it would not start
        _start_detached([binary, "--no-sandbox", "-s", resolved])
        return
    _start_detached([binary, "-s", resolved])


def list_pkcs11_slots(lib_path: str) -> list[PKCS11SlotInfo]:
    """List slots with an inserted token in the given PKCS#11 library."""
    import pkcs11

    if not Path(lib_path).exists():
        raise FileNotFoundError(tr("Libreria PKCS#11 non trovata: {lib_path}").format(lib_path=lib_path))

    lib = pkcs11.lib(lib_path)
    slots = lib.get_slots(token_present=True)
    result: list[PKCS11SlotInfo] = []
    for idx, slot in enumerate(slots):
        try:
            tok = slot.get_token()
            tok_label = str(tok.label).strip()
            mfr = str(tok.manufacturer_id).strip()
        except Exception:
            tok_label = "(Token)"
            mfr = ""
        result.append(
            PKCS11SlotInfo(
                slot_index=idx,
                slot_id=int(slot.slot_id),
                description=str(slot.slot_description).strip(),
                token_label=tok_label,
                manufacturer=mfr,
            )
        )
    return result


def qualified_statements(cert: asn1_x509.Certificate) -> tuple[bool, bool]:
    """(qualified for signatures in the EU, key in a qualified device), as the certificate
    declares (ETSI EN 319 412-5). The issuer is not checked against the EU trusted lists."""
    try:
        for ext in cert["tbs_certificate"]["extensions"]:
            if ext["extn_id"].dotted != "1.3.6.1.5.5.7.1.3":
                continue
            found = {}
            for item in QcStatements.load(ext["extn_value"].contents):
                found[item["statement_id"].dotted] = item
            if "0.4.0.1862.1.1" not in found or "0.4.0.1862.1.7" in found:
                return False, False  # not qualified, or qualified under a non-EU law
            kinds = found.get("0.4.0.1862.1.6")
            if kinds is not None and "qct_esign" not in kinds["statement_info"].native:
                return False, False  # for seals or web sites
            return True, "0.4.0.1862.1.4" in found
    except (ValueError, TypeError, KeyError):
        pass
    return False, False


def list_pkcs11_certificates(
    lib_path: str, slot_index: int, card_pin: str
) -> list[PKCS11CertInfo]:
    """Open a PKCS#11 session with `card_pin` and list certificates + key auth flags."""
    import pkcs11
    from pkcs11 import Attribute, ObjectClass

    lib = pkcs11.lib(lib_path)
    slots = lib.get_slots(token_present=True)
    if not (0 <= slot_index < len(slots)):
        raise ValueError(tr("Slot {slot_index} non trovato (trovati {n} slot con token).").format(slot_index=slot_index, n=len(slots)))

    token = slots[slot_index].get_token()
    certs: list[PKCS11CertInfo] = []

    with token.open(user_pin=card_pin) as session:
        # Map private key IDs/labels -> CKA_ALWAYS_AUTHENTICATE
        key_always_auth_by_id: dict[bytes, bool] = {}
        key_always_auth_by_label: dict[str, bool] = {}
        for priv in session.get_objects({Attribute.CLASS: ObjectClass.PRIVATE_KEY}):
            try:
                always_auth = bool(priv[Attribute.ALWAYS_AUTHENTICATE])
            except Exception:
                always_auth = False
            try:
                kid = bytes(priv[Attribute.ID])
                key_always_auth_by_id[kid] = always_auth
            except Exception:
                pass
            try:
                klbl = str(priv[Attribute.LABEL]).strip()
                if klbl:
                    key_always_auth_by_label[klbl] = always_auth
            except Exception:
                pass

        for cert_obj in session.get_objects({Attribute.CLASS: ObjectClass.CERTIFICATE}):
            try:
                der = bytes(cert_obj[Attribute.VALUE])
                parsed = asn1_x509.Certificate.load(der)
            except Exception:
                continue

            try:
                label = str(cert_obj[Attribute.LABEL]).strip()
            except Exception:
                label = ""
            try:
                cid = bytes(cert_obj[Attribute.ID])
            except Exception:
                cid = b""

            # Only include certificates that have a matching private key on the token
            has_key = (cid in key_always_auth_by_id) or (label in key_always_auth_by_label)
            if not has_key and (key_always_auth_by_id or key_always_auth_by_label):
                continue

            req_sign_pin = key_always_auth_by_id.get(
                cid, key_always_auth_by_label.get(label, False)
            )
            subj = parsed.subject.native
            iss = parsed.issuer.native
            subject_cn = str(subj.get("common_name") or subj.get("organization_name") or label or tr("Certificato"))
            issuer_cn = str(iss.get("common_name") or iss.get("organization_name") or "")
            not_after = parsed.not_valid_after.strftime(tr("%d/%m/%Y"))
            usage = parsed.key_usage_value.native if parsed.key_usage_value is not None else set()

            qualified, device = qualified_statements(parsed)

            certs.append(
                PKCS11CertInfo(
                    label=label,
                    cert_id=cid,
                    subject_cn=subject_cn,
                    issuer_cn=issuer_cn,
                    not_after=not_after,
                    requires_sign_pin=req_sign_pin,
                    for_signature="non_repudiation" in usage,
                    expired=parsed.not_valid_after < datetime.now(timezone.utc),
                    qualified=qualified,
                    qualified_device=device,
                )
            )

    # Certificates meant for signing first, expired ones last
    certs.sort(key=lambda c: (c.expired, not c.for_signature, not c.needs_second_pin, c.label))
    return certs


def _inherited(page, key: str, default=None):
    """Page attribute, looked up in the parent nodes too as the PDF format allows."""
    node = page
    for _ in range(50):
        value = node.get(key)
        if value is not None:
            return value
        if "/Parent" not in node:
            break
        node = node["/Parent"]
    return default


def _preset_rect(page_w: float, page_h: float, position: StampPosition) -> Rect:
    margin = 24.0
    w = min(DEFAULT_SIZE[0], page_w - 2 * margin)
    h = min(DEFAULT_SIZE[1], page_h - 2 * margin)
    x = margin if position.endswith("left") else page_w - margin - w
    y = margin if position.startswith("top") else page_h - margin - h
    return (x / page_w, y / page_h, (x + w) / page_w, (y + h) / page_h)


def _field_box(page, rect: Rect | None, position: StampPosition) -> tuple[tuple, int]:
    """Signature box in PDF coordinates, and the page rotation."""
    box = _inherited(page, "/CropBox") or _inherited(page, "/MediaBox")
    left, bottom, right, top = (float(v) for v in box)
    left, right, bottom, top = min(left, right), max(left, right), min(bottom, top), max(bottom, top)
    w, h = right - left, top - bottom
    rot = int(_inherited(page, "/Rotate", 0)) % 360
    if rect is None:
        rect = _preset_rect(*((h, w) if rot % 180 == 90 else (w, h)), position)
    u1, v1 = display_to_source(rect[0], rect[1], rot)
    u2, v2 = display_to_source(rect[2], rect[3], rot)
    xs = sorted((left + u1 * w, left + u2 * w))
    ys = sorted((top - v1 * h, top - v2 * h))
    return (xs[0], ys[0], xs[1], ys[1]), rot


TSA_HTTPS_MESSAGE = (
    tr("Con utente o password TSA serve un indirizzo https://, "
    "altrimenti le credenziali viaggerebbero in chiaro.")
)


def is_https(url: str) -> bool:
    return url.strip().lower().startswith("https://")


class _CheckedTimeStamper(HTTPTimeStamper):
    """Time stamping client that explains why no time stamp was obtained."""

    async def async_timestamp(self, message_digest, md_algorithm):
        try:
            return await super().async_timestamp(message_digest, md_algorithm)
        except Exception as e:  # unreachable, refused, or not a time stamping server
            cause = e.__cause__ or e
            raise TimestampRequestError(
                tr("Il server di marca temporale non ha funzionato:\n{url}\n"
                "{value}").format(url=self.url, value=str(cause) or type(cause).__name__)
            ) from e


def _make_timestamper(url: str, user: str, password: str) -> _CheckedTimeStamper | None:
    url = url.strip()
    if not url:
        return None
    if (user.strip() or password) and not is_https(url):
        raise ValueError(TSA_HTTPS_MESSAGE)
    auth = (user, password) if user.strip() else None
    return _CheckedTimeStamper(url, auth=auth, timeout=15)


def test_tsa(url: str, user: str = "", password: str = "") -> str:
    """Get a sample time stamp and describe it. Raises if the server does not work."""
    stamper = _make_timestamper(url, user, password)
    digest = hashlib.sha256(b"Kolumella: prova del server").digest()
    token = asyncio.run(stamper.async_timestamp(digest, "sha256"))
    info = token["content"]["encap_content_info"]["content"].parsed
    when = info["gen_time"].native.astimezone()
    date = when.strftime(tr("%d/%m/%Y %H:%M:%S"))
    return tr("Ora certificata: {date}").format(date=date)


def _cades_signature(data: bytes, signer, detached: bool, timestamper) -> bytes:
    signature = asyncio.run(
        signer.async_sign_general_data(
            data,
            "sha256",
            detached=detached,
            use_cades=True,
            timestamper=timestamper,
            signed_attr_settings=PdfCMSSignedAttributes(signing_time=datetime.now(timezone.utc)),
        )
    )
    return signature.dump()


def sign_file_cades(
    input_file: Path,
    output_file: Path,
    signer: ph_signers.Signer,
    tsa_url: str = "",
    tsa_user: str = "",
    tsa_password: str = "",
) -> None:
    """Wrap `input_file` in a CAdES SHA-256 envelope (.p7m): the file is stored inside it."""
    timestamper = _make_timestamper(tsa_url, tsa_user, tsa_password)
    envelope = _cades_signature(input_file.read_bytes(), signer, False, timestamper)
    atomic_write_bytes(output_file, envelope)


def sign_file_asics(
    input_file: Path,
    output_file: Path,
    signer: ph_signers.Signer,
    data_name: str,
    tsa_url: str = "",
    tsa_user: str = "",
    tsa_password: str = "",
) -> None:
    """Put `input_file`, called `data_name`, and its detached CAdES signature in an ASiC-S
    container (ETSI EN 319 162-1): a ZIP file with exactly one document."""
    timestamper = _make_timestamper(tsa_url, tsa_user, tsa_password)
    data = input_file.read_bytes()
    signature = _cades_signature(data, signer, True, timestamper)
    now = time.localtime()[:6]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        # The type comes first and uncompressed: programs recognize the file by it
        for name, content, method in (
            ("mimetype", b"application/vnd.etsi.asic-s+zip", zipfile.ZIP_STORED),
            (data_name, data, zipfile.ZIP_DEFLATED),
            ("META-INF/signature.p7s", signature, zipfile.ZIP_DEFLATED),
        ):
            info = zipfile.ZipInfo(name, now)
            info.compress_type = method
            info.external_attr = 0o644 << 16
            z.writestr(info, content)
    atomic_write_bytes(output_file, out.getvalue())


def sign_pdf_with_signer(
    input_pdf: Path,
    output_pdf: Path,
    signer: ph_signers.Signer,
    reason: str = "",
    location: str = "",
    visible: bool = False,
    visible_page: int = -1,
    visible_position: StampPosition = "bottom_right",
    tsa_url: str = "",
    tsa_user: str = "",
    tsa_password: str = "",
    visible_rect: Rect | None = None,
    stamp: StampSpec | None = None,
) -> None:
    """Apply a PAdES SHA-256 signature to `input_pdf` and write to `output_pdf`."""
    timestamper = _make_timestamper(tsa_url, tsa_user, tsa_password)

    # Ensure unique signature field name (in case the PDF already has signatures)
    field_name = "Kolumella_Sig_1"

    with tempfile.TemporaryDirectory(prefix="kolumella-") as work, open(input_pdf, "rb") as inf:
        w = IncrementalPdfFileWriter(inf)
        existing_fields = {
            f[0] for f in ph_fields.enumerate_sig_fields(w.prev)
        }
        idx = 1
        while f"Kolumella_Sig_{idx}" in existing_fields:
            idx += 1
        field_name = f"Kolumella_Sig_{idx}"

        total_pages = int(w.root["/Pages"]["/Count"])
        target_page = (total_pages - 1) if visible_page < 0 else min(visible_page, total_pages - 1)

        sig_field_spec = None
        stamp_style = None
        if visible:
            page = w.prev.find_page_for_modification(target_page)[0].get_object()
            box, rot = _field_box(page, visible_rect, visible_position)
            sig_field_spec = ph_fields.SigFieldSpec(
                sig_field_name=field_name,
                on_page=target_page,
                box=box,
            )
            if stamp is None:
                stamp = StampSpec(text=stamp_text(signer.subject_name, datetime.now()))
            drawing = Path(work) / "riquadro.pdf"
            drawing.write_bytes(stamp_pdf(box[2] - box[0], box[3] - box[1], rot, stamp))
            stamp_style = StaticStampStyle.from_pdf_file(
                str(drawing),
                border_width=0,
                background_layout=ph_layout.SimpleBoxLayoutRule(
                    x_align=ph_layout.AxisAlignment.ALIGN_MID,
                    y_align=ph_layout.AxisAlignment.ALIGN_MID,
                    margins=ph_layout.Margins.uniform(0),
                ),
            )

        meta = ph_signers.PdfSignatureMetadata(
            field_name=field_name,
            md_algorithm="sha256",
            subfilter=SigSeedSubFilter.PADES,
            reason=reason.strip() or None,
            location=location.strip() or None,
        )

        pdf_signer = ph_signers.PdfSigner(
            signature_meta=meta,
            signer=signer,
            stamp_style=stamp_style,
            timestamper=timestamper,
            new_field_spec=sig_field_spec,
        )

        # Sign in memory: a wrong PIN or a network error leaves `output_pdf` untouched
        out = io.BytesIO()
        pdf_signer.sign_pdf(w, output=out)

    atomic_write_bytes(output_pdf, out.getvalue())


def sign_pdf_pkcs11(
    input_pdf: Path,
    output_pdf: Path,
    config: SignConfig,
) -> None:
    """Sign `input_pdf` in PAdES, CAdES or ASiC-S (SHA-256) using a PKCS#11 smart card / token
    (supporting both cards with one PIN and cards with card PIN + signature PIN)."""
    import pkcs11
    from pyhanko.sign.pkcs11 import PKCS11Signer

    lib = pkcs11.lib(config.pkcs11_lib)
    slots = lib.get_slots(token_present=True)
    if not (0 <= config.slot_index < len(slots)):
        raise ValueError(tr("Slot {slot_index} non trovato.").format(slot_index=config.slot_index))

    token = slots[config.slot_index].get_token()

    # Pass sign_pin to kh.sign(..., pin=sign_pin) for CKA_ALWAYS_AUTHENTICATE keys (dual-PIN cards)
    base_sign_kwargs = {"pin": config.sign_pin} if config.sign_pin else None

    with token.open(user_pin=config.card_pin) as session:
        use_id = bool(config.cert_id)
        signer = PKCS11Signer(
            pkcs11_session=session,
            cert_label=None if use_id else (config.cert_label or None),
            key_label=None if use_id else (config.cert_label or None),
            cert_id=config.cert_id if use_id else None,
            key_id=config.cert_id if use_id else None,
            base_sign_kwargs=base_sign_kwargs,
        )
        tsa = {
            "tsa_url": config.tsa_url,
            "tsa_user": config.tsa_user,
            "tsa_password": config.tsa_password,
        }
        if config.format == "cades":
            sign_file_cades(input_pdf, output_pdf, signer, **tsa)
            return
        if config.format == "asics":
            sign_file_asics(input_pdf, output_pdf, signer, config.data_name, **tsa)
            return
        stamp = config.stamp
        if stamp is not None and stamp.text:
            stamp = stamp.with_text(stamp_text(signer.subject_name, datetime.now()))
        sign_pdf_with_signer(
            input_pdf=input_pdf,
            output_pdf=output_pdf,
            signer=signer,
            reason=config.reason,
            location=config.location,
            visible=config.visible,
            visible_page=config.visible_page,
            visible_position=config.visible_position,
            visible_rect=config.visible_rect,
            stamp=stamp,
            **tsa,
        )
