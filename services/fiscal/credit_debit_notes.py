"""Safe WSFEv1 credit/debit-note workflow linked to an authorized original invoice.

This module does not calculate taxes or decide the legal grounds for an adjustment.
The operator must submit the complete tax breakdown approved for the transaction.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .exceptions import (
    FiscalAuthorizationError,
    FiscalAuthorizationUnknown,
    FiscalConfigurationError,
    FiscalTenantError,
)
from .wsfev1_client import validate_invoice_request


# ARCA's current "Consideraciones para la solicitud" page limits NC/ND
# requests to codes 02, 03, 07 and 08. The WSFEv1 v4.8 manual also
# enumerates C note types 12/13; until this discrepancy is clarified
# by ARCA or a tax specialist, the product deliberately refuses C notes.
NOTE_TYPES = {
    "debit": {1: 2, 6: 7},
    "credit": {1: 3, 6: 8},
}
NOTE_SOURCE_TYPES = {"debit": "debit_note", "credit": "credit_note"}
AMOUNT_FIELDS = ("ImpTotal", "ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib")
ALLOWED_AMOUNT_INPUTS = set(AMOUNT_FIELDS) | {"Iva", "Tributos"}


def _first_detail(payload: dict) -> dict:
    details = (payload.get("FeDetReq") or {}).get("FECAEDetRequest")
    if isinstance(details, dict):
        return details
    if isinstance(details, list) and len(details) == 1 and isinstance(details[0], dict):
        return details[0]
    raise FiscalAuthorizationError("El comprobante original no conserva un detalle fiscal único.")


def _decimal(value, label: str) -> Decimal:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FiscalAuthorizationError(f"El importe {label} no es válido.") from exc
    if not amount.is_finite() or amount < 0:
        raise FiscalAuthorizationError(f"El importe {label} debe ser finito y no negativo.")
    return amount.quantize(Decimal("0.01"))


class FiscalCreditDebitNoteService:
    @staticmethod
    def build_payload(*, original_document, kind: str, amounts: dict, timezone_name="America/Argentina/Buenos_Aires", issued_on: date | None = None):
        """Build a single-associated-document note without inferring its amounts or tax treatment."""
        kind = str(kind or "").strip().lower()
        if kind not in NOTE_TYPES:
            raise FiscalAuthorizationError("El tipo de ajuste debe ser credit o debit.")
        if getattr(original_document, "source_type", None) != "sale":
            raise FiscalAuthorizationError("Solo se pueden ajustar facturas originales emitidas por StockArMobile.")
        cae = str(getattr(original_document, "cae", "") or "")
        if getattr(original_document, "status", None) != "authorized" or not re.fullmatch(r"[0-9]{14}", cae):
            raise FiscalAuthorizationError("Solo se puede ajustar un comprobante original autorizado y con CAE válido.")
        original_type = int(getattr(original_document, "cbte_tipo", 0) or 0)
        note_type = NOTE_TYPES[kind].get(original_type)
        if note_type is None:
            raise FiscalAuthorizationError("Por ahora solo se admiten facturas A o B emitidas por StockArMobile como comprobante original. Las notas sobre comprobantes C permanecen bloqueadas hasta aclarar una discrepancia en la documentación oficial.")
        if not isinstance(amounts, dict) or set(amounts) - ALLOWED_AMOUNT_INPUTS:
            raise FiscalAuthorizationError("El detalle de importes contiene campos no admitidos.")
        missing = [field for field in AMOUNT_FIELDS if field not in amounts]
        if missing:
            raise FiscalAuthorizationError("Faltan importes fiscales explícitos: " + ", ".join(missing))
        total = _decimal(amounts["ImpTotal"], "total")
        if total <= 0:
            raise FiscalAuthorizationError("La nota debe tener un importe positivo.")
        original_total = _decimal(getattr(original_document, "total_amount", None), "comprobante original")
        if kind == "credit" and total > original_total:
            raise FiscalAuthorizationError("La nota de crédito no puede superar el total del comprobante original.")

        try:
            original_payload = json.loads(original_document.request_payload_json or "")
        except (TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("El comprobante original no conserva la solicitud fiscal necesaria para asociarlo.") from exc
        if not isinstance(original_payload, dict):
            raise FiscalAuthorizationError("La solicitud fiscal original no tiene un formato válido.")
        header = original_payload.get("FeCabReq")
        original_detail = _first_detail(original_payload)
        issuer_snapshot = original_payload.get("issuer")
        receiver_snapshot = original_payload.get("receiver")
        try:
            if not isinstance(header, dict) or int(header["CbteTipo"]) != original_type:
                raise ValueError("CbteTipo")
            if int(header["PtoVta"]) != int(original_document.pos_number):
                raise ValueError("PtoVta")
            if int(original_detail["CbteDesde"]) != int(original_document.cbte_number):
                raise ValueError("CbteDesde")
            if int(original_detail["CbteHasta"]) != int(original_document.cbte_number):
                raise ValueError("CbteHasta")
            if int(original_detail["DocTipo"]) != int(original_document.receiver_doc_type):
                raise ValueError("DocTipo")
            if str(original_detail["DocNro"]) != str(original_document.receiver_doc_number):
                raise ValueError("DocNro")
            if not isinstance(issuer_snapshot, dict) or str(issuer_snapshot.get("cuit")) != str(original_document.issuer_cuit):
                raise ValueError("issuer CUIT")
            if not isinstance(receiver_snapshot, dict):
                raise ValueError("receiver snapshot")
            if int(receiver_snapshot["doc_type"]) != int(original_detail["DocTipo"]):
                raise ValueError("receiver doc_type")
            if int(receiver_snapshot["doc_number"]) != int(original_detail["DocNro"]):
                raise ValueError("receiver doc_number")
            if int(receiver_snapshot["iva_condition_id"]) != int(original_detail["CondicionIVAReceptorId"]):
                raise ValueError("receiver IVA condition")
        except (KeyError, TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("La fotografía fiscal del comprobante original no coincide con su identidad autorizada.") from exc
        original_date = str(original_detail.get("CbteFch") or "")
        try:
            datetime.strptime(original_date, "%Y%m%d")
        except ValueError as exc:
            raise FiscalAuthorizationError("La fecha histórica del comprobante original no es válida; no se puede asociar la nota.") from exc

        try:
            zone = ZoneInfo(str(timezone_name or "America/Argentina/Buenos_Aires"))
        except ZoneInfoNotFoundError as exc:
            raise FiscalConfigurationError("La zona horaria de la empresa no es válida para emitir la nota.") from exc
        note_date = issued_on or datetime.now(timezone.utc).astimezone(zone).date()
        if not isinstance(note_date, date):
            raise FiscalAuthorizationError("La fecha de emisión de la nota no es válida.")

        for meta in ("issuer", "receiver"):
            if not isinstance(original_payload.get(meta), dict):
                raise FiscalAuthorizationError(f"El comprobante original no conserva los datos históricos del {meta}.")
        if not original_payload["issuer"].get("legal_name") or not original_payload["issuer"].get("address"):
            raise FiscalAuthorizationError("El comprobante original no conserva la identidad fiscal histórica del emisor.")
        if not original_payload["receiver"].get("legal_name"):
            raise FiscalAuthorizationError("El comprobante original no conserva la identidad fiscal histórica del receptor.")

        association = {
            "Tipo": original_type,
            "PtoVta": int(original_document.pos_number),
            "Nro": int(original_document.cbte_number),
            "Cuit": str(original_document.issuer_cuit),
            "CbteFch": original_date,
        }
        if association["Cuit"] != str(issuer_snapshot.get("cuit") or ""):
            raise FiscalAuthorizationError("La CUIT del comprobante asociado no coincide con la fotografía histórica del emisor.")
        detail = {
            "Concepto": int(original_detail["Concepto"]),
            "DocTipo": int(original_detail["DocTipo"]),
            "DocNro": int(original_detail["DocNro"]),
            "CbteDesde": 1,
            "CbteHasta": 1,
            "CbteFch": note_date.strftime("%Y%m%d"),
            "ImpTotal": total,
            "ImpTotConc": _decimal(amounts["ImpTotConc"], "conceptos no gravados"),
            "ImpNeto": _decimal(amounts["ImpNeto"], "neto"),
            "ImpOpEx": _decimal(amounts["ImpOpEx"], "exento"),
            "ImpIVA": _decimal(amounts["ImpIVA"], "IVA"),
            "ImpTrib": _decimal(amounts["ImpTrib"], "tributos"),
            "MonId": str(original_detail.get("MonId") or original_document.currency_code or "PES"),
            "MonCotiz": Decimal(str(original_detail.get("MonCotiz") or original_document.exchange_rate or "1")),
            "CondicionIVAReceptorId": int(original_detail["CondicionIVAReceptorId"]),
            "CbtesAsoc": {"CbteAsoc": [association]},
        }
        for field in ("FchServDesde", "FchServHasta", "FchVtoPago"):
            if original_detail.get(field):
                detail[field] = original_detail[field]
        for field in ("Iva", "Tributos"):
            if field in amounts:
                detail[field] = amounts[field]

        amount_values = {field: _decimal(amounts[field], field) for field in AMOUNT_FIELDS}
        line_description = (
            f"Ajuste por nota de crédito sobre {original_type} "
            f"{int(original_document.pos_number):05d}-{int(original_document.cbte_number):08d}"
            if kind == "credit" else
            f"Ajuste por nota de débito sobre {original_type} "
            f"{int(original_document.pos_number):05d}-{int(original_document.cbte_number):08d}"
        )
        payload = {
            "FeCabReq": {
                "CantReg": 1,
                "PtoVta": int(original_document.pos_number),
                "CbteTipo": note_type,
            },
            "FeDetReq": {"FECAEDetRequest": [detail]},
            "issuer": dict(original_payload["issuer"]),
            "receiver": dict(original_payload["receiver"]),
            "presentation": {"lines": [{
                "description": line_description,
                "quantity": Decimal("1"),
                "unit_price": total,
                "discount": Decimal("0"),
                "line_total": total,
                "iva_treatment": "ajuste_fiscal",
                "iva_rate_id": None,
                "price_includes_iva": None,
            }]},
            "totals": amount_values,
        }
        validate_invoice_request(payload)
        return payload

    @staticmethod
    def issue(
        db_session,
        *,
        company_id: int,
        original_document_id: int,
        kind: str,
        amounts: dict,
        idempotency_token: str,
        confirm_no_external_adjustments: bool = False,
    ):
        from app import FiscalDocument
        from .authorization_service import FiscalAuthorizationService
        from .connection_service import resolve_connection

        kind = str(kind or "").strip().lower()
        if kind not in NOTE_TYPES:
            raise FiscalAuthorizationError("El tipo de ajuste debe ser credit o debit.")
        if kind == "credit" and confirm_no_external_adjustments is not True:
            raise FiscalAuthorizationError(
                "Antes de emitir una nota de crédito, verificá en ARCA que no existan otras notas o ajustes emitidos fuera de StockArMobile y confirmá esa revisión."
            )
        token = str(idempotency_token or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_-]{7,95}", token):
            raise FiscalAuthorizationError("Se requiere una clave de idempotencia estable de 8 a 96 caracteres.")
        source_type = NOTE_SOURCE_TYPES[kind]
        idempotency_key = f"{source_type}:{int(original_document_id)}:{token}"
        if len(idempotency_key) > 128:
            raise FiscalAuthorizationError("La clave de idempotencia resultante supera el máximo admitido.")

        original = FiscalDocument.query.filter_by(
            id=int(original_document_id), company_id=int(company_id)
        ).with_for_update().first()
        if original is None:
            raise FiscalTenantError("El comprobante original no pertenece a esta empresa.")
        # A note stays on the profile that issued the original document even
        # when the tenant has since selected the other credential profile.
        company, connection = resolve_connection(
            company_id=company_id,
            connection_id=original.connection_id,
            require_ready=True,
        )
        if (
            original.environment != connection.environment
            or original.issuer_cuit != connection.issuer_cuit
        ):
            raise FiscalTenantError("La nota debe emitirse con la misma CUIT y ambiente del comprobante original.")
        if str(connection.environment or "").strip().lower() != "homologacion":
            raise FiscalConfigurationError(
                "La emisión de notas de crédito/débito permanece habilitada solo para homologación. "
                "Producción requiere revisión tributaria, homologación documentada y una habilitación independiente."
            )

        timezone_name = getattr(company, "timezone", None) or "America/Argentina/Buenos_Aires"
        payload = FiscalCreditDebitNoteService.build_payload(
            original_document=original,
            kind=kind,
            amounts=amounts,
            timezone_name=timezone_name,
        )
        note_total = Decimal(str(payload["FeDetReq"]["FECAEDetRequest"][0]["ImpTotal"]))

        related_notes = FiscalDocument.query.filter_by(
            company_id=int(company_id),
            issuer_cuit=connection.issuer_cuit,
            environment=connection.environment,
            source_type=source_type,
            source_id=original.id,
        ).all()
        for prior in related_notes:
            if prior.idempotency_key != idempotency_key and prior.status in {"pending", "unknown"}:
                raise FiscalAuthorizationUnknown(
                    "Ya existe una nota pendiente o indeterminada asociada a esta factura. Reconciliá ese intento con su misma clave antes de emitir otra."
                )
        if kind == "credit":
            already_credited = sum(
                (Decimal(str(prior.total_amount or 0)) for prior in related_notes
                 if prior.idempotency_key != idempotency_key and prior.status == "authorized"),
                Decimal("0.00"),
            )
            original_total = Decimal(str(original.total_amount))
            if already_credited + note_total > original_total:
                raise FiscalAuthorizationError(
                    "El total acumulado de notas de crédito registradas en StockArMobile superaría el comprobante original. Revisá también los ajustes externos directamente en ARCA."
                )

        document = FiscalAuthorizationService.authorize(
            db_session,
            company_id=int(company_id),
            connection_id=int(original.connection_id),
            pos_number=int(original.pos_number),
            cbte_tipo=int(payload["FeCabReq"]["CbteTipo"]),
            payload=payload,
            idempotency_key=idempotency_key,
            source_type=source_type,
            source_id=original.id,
            branch_id=original.branch_id,
            total_amount=note_total,
        )
        return document
