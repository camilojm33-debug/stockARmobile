"""CAЕ authorization orchestration with tenant isolation and timeout reconciliation."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import hashlib
import json

from .connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
from .exceptions import (
    FiscalAuthorizationError,
    FiscalAuthorizationUnknown,
    FiscalConfigurationError,
    FiscalTenantError,
)
from .wsaa_client import WSAAClient
from .wsfev1_client import WSFEv1Client, validate_invoice_request


def _json_default(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _fingerprint(value: dict) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _first_item(value):
    if isinstance(value, list):
        return value[0] if value else {}
    return value if isinstance(value, dict) else {}


def _parse_date(value):
    raw = str(value or "").strip()
    if len(raw) == 8 and raw.isdigit():
        try:
            return datetime.strptime(raw, "%Y%m%d").date()
        except ValueError:
            return None
    return None


def _extract_result(response: dict) -> dict:
    return _first_item(response.get("ResultGet"))


def _extract_observations(result: dict) -> list:
    container = result.get("Observaciones") or {}
    rows = container.get("Obs") if isinstance(container, dict) else None
    if rows is None:
        return []
    return rows if isinstance(rows, list) else [rows]


def _record_event(db_session, *, document, event_type: str, summary: str, details: dict | None = None):
    from app import FiscalDocumentEvent

    db_session.add(FiscalDocumentEvent(
        company_id=document.company_id,
        connection_id=document.connection_id,
        fiscal_document_id=document.id,
        event_type=event_type,
        summary=summary[:500],
        details_json=json.dumps(details or {}, ensure_ascii=False, default=_json_default),
    ))


class FiscalAuthorizationService:
    """Authorize one invoice at a time and never blindly repeat an ambiguous request."""

    @staticmethod
    def authorize(
        db_session,
        *,
        company_id: int,
        pos_number: int,
        cbte_tipo: int,
        payload: dict,
        idempotency_key: str,
        source_type: str = "sale",
        source_id: int | None = None,
        branch_id: int | None = None,
        total_amount: Decimal | str | int,
        wsaa_client=None,
        wsfe_client_factory=None,
    ):
        from app import FiscalConnection, FiscalDocument, FiscalDocumentEvent, FiscalPointOfSale

        key = (idempotency_key or "").strip()
        if not key or len(key) > 128:
            raise FiscalAuthorizationError("Se requiere una clave de idempotencia de hasta 128 caracteres.")
        company, connection = resolve_connection(company_id=company_id, require_ready=True)
        issuer_cuit = connection.issuer_cuit
        if branch_id is not None:
            from app import Branch
            if Branch.query.filter_by(id=branch_id, company_id=company_id).first() is None:
                raise FiscalTenantError("La sucursal indicada no pertenece a esta empresa.")
        pos = FiscalPointOfSale.query.filter_by(
            company_id=company_id, connection_id=connection.id, pos_number=int(pos_number), active=True
        ).first()
        if pos is None:
            raise FiscalConfigurationError("El punto de venta ARCA no está registrado y activo para esta empresa.")

        existing = FiscalDocument.query.filter_by(company_id=company_id, idempotency_key=key).first()
        if existing and existing.status == "authorized":
            return existing
        if existing and existing.status == "rejected":
            return existing
        if existing and existing.status in {"pending", "unknown"}:
            # Existing attempts are only reconciled. They are never re-submitted automatically.
            credentials = load_credentials(company_id=company_id, connection_id=connection.id)
            ticket = get_or_refresh_ticket(
                db_session, company_id=company_id, connection=connection,
                credentials=credentials, wsaa_client=wsaa_client or WSAAClient(),
            )
            auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": issuer_cuit}
            factory = wsfe_client_factory or (lambda env: WSFEv1Client(environment=env))
            client = factory(connection.environment)
            try:
                consult = client.consult_document(
                    auth=auth, pos_number=existing.pos_number,
                    cbte_tipo=existing.cbte_tipo, cbte_number=existing.cbte_number,
                )
            except Exception as exc:
                raise FiscalAuthorizationUnknown(
                    "El comprobante tiene un resultado pendiente/indeterminado. No se volvió a enviar; consultá su estado antes de reintentar."
                ) from exc
            result = _extract_result(consult)
            if result.get("Resultado") == "A" and result.get("CodAutorizacion"):
                FiscalAuthorizationService._mark_authorized(db_session, existing, result)
                return existing
            if result.get("Resultado") == "R":
                existing.status = "rejected"
                existing.result_code = "R"
                existing.response_summary_json = json.dumps({"result": "R", "observations": _extract_observations(result)}, ensure_ascii=False)
                _record_event(db_session, document=existing, event_type="reconciled_rejected", summary="ARCA informó rechazo al consultar el comprobante.")
                db_session.commit()
                return existing
            raise FiscalAuthorizationUnknown(
                "ARCA todavía no confirma el comprobante. Se conservó el intento y no se enviará otra vez automáticamente."
            )

        try:
            normalized = validate_invoice_request(payload)
        except FiscalAuthorizationError:
            raise
        header = normalized["FeCabReq"]
        detail = normalized["FeDetReq"]["FECAEDetRequest"][0]
        if int(header.get("PtoVta", -1)) != int(pos_number) or int(header.get("CbteTipo", -1)) != int(cbte_tipo):
            raise FiscalAuthorizationError("El punto de venta y el tipo de comprobante del pedido no coinciden con los parámetros de emisión.")
        if branch_id is not None and pos.branch_id not in (None, branch_id):
            raise FiscalConfigurationError("El punto de venta seleccionado está asignado a otra sucursal.")
        if branch_id is not None and pos.branch_id is None:
            raise FiscalConfigurationError("El punto de venta no está asignado a la sucursal de la venta.")

        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        wsaa = wsaa_client or WSAAClient()
        ticket = get_or_refresh_ticket(
            db_session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=wsaa,
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": issuer_cuit}
        factory = wsfe_client_factory or (lambda env: WSFEv1Client(environment=env))
        client = factory(connection.environment)

        # Serialize the per-tenant connection while reading ARCA's current sequence.
        locked = FiscalConnection.query.filter_by(id=connection.id, company_id=company_id).with_for_update().first()
        if locked is None:
            raise FiscalTenantError("La conexión fiscal dejó de pertenecer a esta empresa.")
        last_result = client.last_authorized(auth=auth, pos_number=int(pos_number), cbte_tipo=int(cbte_tipo))
        last_number = int(last_result.get("CbteNro") or 0)
        next_number = last_number + 1
        detail["CbteDesde"] = next_number
        detail["CbteHasta"] = next_number
        normalized["FeCabReq"]["CantReg"] = 1
        fingerprint = _fingerprint({
            "issuer_cuit": issuer_cuit, "environment": connection.environment,
            "pos_number": int(pos_number), "cbte_tipo": int(cbte_tipo), "payload": normalized,
        })
        amount = Decimal(str(total_amount))
        document = FiscalDocument(
            company_id=company_id,
            connection_id=connection.id,
            branch_id=branch_id,
            source_type=(source_type or "sale")[:24],
            source_id=source_id,
            idempotency_key=key,
            issuer_cuit=issuer_cuit,
            environment=connection.environment,
            cbte_tipo=int(cbte_tipo),
            pos_number=int(pos_number),
            cbte_number=next_number,
            status="pending",
            receiver_doc_type=int(detail["DocTipo"]),
            receiver_doc_number=str(detail["DocNro"]),
            currency_code=str(detail.get("MonId") or "PES")[:3],
            exchange_rate=Decimal(str(detail.get("MonCotiz") or "1")),
            total_amount=amount,
            request_fingerprint=fingerprint,
        )
        db_session.add(document)
        db_session.flush()
        _record_event(
            db_session, document=document, event_type="authorization_started",
            summary="Solicitud de CAE preparada y numeración consultada a ARCA.",
            details={"pos_number": int(pos_number), "cbte_tipo": int(cbte_tipo), "cbte_number": next_number, "request_fingerprint": fingerprint},
        )
        # Persist the pending state before calling ARCA. A process crash can be reconciled later.
        db_session.commit()

        try:
            response = client.request_cae(auth=auth, payload=normalized)
        except Exception as request_error:
            document.status = "unknown"
            _record_event(
                db_session, document=document, event_type="authorization_ambiguous",
                summary="La solicitud no obtuvo una respuesta concluyente; se requiere consulta antes de reintentar.",
                details={"error_type": type(request_error).__name__},
            )
            db_session.commit()
            try:
                consult = client.consult_document(
                    auth=auth, pos_number=document.pos_number,
                    cbte_tipo=document.cbte_tipo, cbte_number=document.cbte_number,
                )
                result = _extract_result(consult)
                if result.get("Resultado") == "A" and result.get("CodAutorizacion"):
                    FiscalAuthorizationService._mark_authorized(db_session, document, result)
                    return document
                if result.get("Resultado") == "R":
                    document.status = "rejected"
                    document.result_code = "R"
                    document.response_summary_json = json.dumps({"result": "R", "observations": _extract_observations(result)}, ensure_ascii=False)
                    _record_event(db_session, document=document, event_type="reconciled_rejected", summary="ARCA confirmó el rechazo al consultar el comprobante.")
                    db_session.commit()
                    return document
            except Exception:
                db_session.rollback()
                # Re-load the durable row after rollback; preserve the unresolved status.
                document = FiscalDocument.query.filter_by(company_id=company_id, idempotency_key=key).first()
                if document:
                    document.status = "unknown"
                    db_session.commit()
            raise FiscalAuthorizationUnknown(
                "No se pudo confirmar la respuesta de ARCA. El intento quedó registrado y no se repetirá para evitar comprobantes duplicados."
            ) from request_error

        result = _extract_result(response)
        details = _first_item((response.get("FeDetResp") or {}).get("FECAEDetResponse"))
        # Depending on the WSDL serializer, the authorization detail is nested under FeDetResp.
        result_code = str(details.get("Resultado") or "").upper()
        if result_code == "A" and details.get("CAE"):
            FiscalAuthorizationService._mark_authorized(db_session, document, details)
            return document
        if result_code == "R":
            document.status = "rejected"
            document.result_code = "R"
            document.response_summary_json = json.dumps({
                "result": "R", "observations": details.get("Observaciones") or [],
                "errors": response.get("Errors") or [],
            }, ensure_ascii=False, default=_json_default)
            _record_event(db_session, document=document, event_type="authorization_rejected", summary="ARCA rechazó el comprobante.", details={"result": "R"})
            db_session.commit()
            return document

        document.status = "unknown"
        _record_event(db_session, document=document, event_type="authorization_unclassified", summary="La respuesta de ARCA no permitió clasificar el resultado.")
        db_session.commit()
        raise FiscalAuthorizationUnknown("La respuesta de ARCA no confirmó aprobación ni rechazo; no se reintentará automáticamente.")

    @staticmethod
    def _mark_authorized(db_session, document, result: dict):
        document.status = "authorized"
        document.result_code = str(result.get("Resultado") or "A")[:8]
        document.cae = str(result.get("CAE") or result.get("CodAutorizacion") or "")[:20] or None
        document.cae_due_date = _parse_date(result.get("CAEFchVto") or result.get("FchVto"))
        document.authorized_at = datetime.utcnow()
        document.response_summary_json = json.dumps({
            "result": document.result_code,
            "cae_due_date": result.get("CAEFchVto") or result.get("FchVto"),
            "observations": _extract_observations(result),
        }, ensure_ascii=False, default=_json_default)
        _record_event(db_session, document=document, event_type="authorization_approved", summary="ARCA autorizó el comprobante y asignó CAE.", details={"cae_last4": (document.cae or "")[-4:]})
        db_session.commit()
