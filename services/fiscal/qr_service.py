"""Official ARCA QR payload generation for CAE-authorized fiscal documents."""
from __future__ import annotations

import base64
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
from urllib.parse import urlencode, urlsplit, urlunsplit

import qrcode

from .exceptions import FiscalAuthorizationError


ARCA_QR_BASE_URL = "https://www.arca.gob.ar/fe/qr/"


def _invoice_date(document) -> str:
    payload = {}
    try:
        payload = json.loads(getattr(document, "request_payload_json", None) or "{}")
    except (TypeError, ValueError):
        payload = {}
    if int(getattr(document, "cbte_tipo", 0) or 0) == 19:
        export_cmp = payload.get("Cmp") if isinstance(payload.get("Cmp"), dict) else {}
        raw = export_cmp.get("Fecha_cbte")
    else:
        rows = ((payload.get("FeDetReq") or {}).get("FECAEDetRequest") or [])
        if isinstance(rows, dict):
            rows = [rows]
        raw = (rows[0].get("CbteFch") if rows and isinstance(rows[0], dict) else None)
    if isinstance(raw, str) and len(raw) == 8 and raw.isdigit():
        try:
            return datetime.strptime(raw, "%Y%m%d").date().isoformat()
        except ValueError:
            pass
    issued_at = getattr(document, "issued_at", None)
    if isinstance(issued_at, datetime):
        return issued_at.date().isoformat()
    if isinstance(issued_at, date):
        return issued_at.isoformat()
    raise FiscalAuthorizationError("El comprobante no tiene una fecha de emisión válida para el QR.")


def build_qr_data(document) -> dict:
    """Return the version-1 ARCA QR JSON for an authorized-by-CAE document."""
    if (getattr(document, "status", None) or "").lower() != "authorized":
        raise FiscalAuthorizationError("Solo se puede generar QR para comprobantes autorizados por ARCA.")
    cae = "".join(ch for ch in str(getattr(document, "cae", None) or "") if ch.isdigit())
    issuer_cuit = "".join(ch for ch in str(getattr(document, "issuer_cuit", None) or "") if ch.isdigit())
    if len(issuer_cuit) != 11 or len(cae) != 14:
        raise FiscalAuthorizationError("El comprobante no tiene una CUIT emisora o CAE válido para el QR.")
    try:
        amount = Decimal(str(document.total_amount))
        exchange_rate = Decimal(str(document.exchange_rate))
        if not amount.is_finite() or amount < 0 or not exchange_rate.is_finite() or exchange_rate <= 0:
            raise ValueError("invalid numeric")
        data = {
            "ver": 1,
            "fecha": _invoice_date(document),
            "cuit": int(issuer_cuit),
            "ptoVta": int(document.pos_number),
            "tipoCmp": int(document.cbte_tipo),
            "nroCmp": int(document.cbte_number),
            "importe": float(amount),
            "moneda": str(document.currency_code or "PES")[:3],
            "ctz": float(exchange_rate),
            "tipoCodAut": "E",
            "codAut": int(cae),
        }
        if document.receiver_doc_type is not None and document.receiver_doc_number:
            receiver_number = "".join(ch for ch in str(document.receiver_doc_number) if ch.isdigit())
            if receiver_number:
                data["tipoDocRec"] = int(document.receiver_doc_type)
                data["nroDocRec"] = int(receiver_number)
    except (InvalidOperation, ValueError, TypeError, AttributeError) as exc:
        raise FiscalAuthorizationError("Los datos del comprobante no son válidos para construir el QR ARCA.") from exc
    return data


def build_qr_url(document) -> str:
    payload = json.dumps(build_qr_data(document), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = base64.b64encode(payload).decode("ascii")
    return ARCA_QR_BASE_URL + "?" + urlencode({"p": encoded})


def create_qr_png(document, *, box_size: int = 6, border: int = 4):
    """Create a PNG BytesIO stream for embedding in a PDF or displaying to users."""
    from io import BytesIO

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=max(2, min(int(box_size), 12)),
        border=max(2, min(int(border), 8)),
    )
    qr.add_data(build_qr_url(document))
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer
