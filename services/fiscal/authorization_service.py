"""CAЕ authorization orchestration with tenant isolation and timeout reconciliation."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from sqlalchemy import text

from .connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
from .exceptions import (
    FiscalAuthorizationError,
    FiscalAuthorizationUnknown,
    FiscalConfigurationError,
    FiscalError,
    FiscalTenantError,
)
from .wsaa_client import WSAAClient
from .wsfev1_client import WSFEv1Client, validate_invoice_request


def _utcnow_naive():
    from datetime import timezone
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
    if not isinstance(response, dict) or response.get("Errors"):
        raise FiscalAuthorizationUnknown("ARCA no devolvió una consulta concluyente.")
    return _first_item(response.get("ResultGet"))


def _last_authorized_number(response: dict) -> int:
    if not isinstance(response, dict) or response.get("Errors"):
        raise FiscalAuthorizationError("ARCA no confirmó el último número autorizado; no se puede reservar numeración.")
    raw_number = response.get("CbteNro")
    if not isinstance(raw_number, (int, str)) or isinstance(raw_number, bool):
        raise FiscalAuthorizationError("ARCA devolvió un último número de comprobante inválido.")
    text = str(raw_number)
    if not text.isascii() or not text.isdigit():
        raise FiscalAuthorizationError("ARCA devolvió un último número de comprobante inválido.")
    return int(text)


def _validate_consulted_document(document, result: dict):
    """Compare ARCA's consultation with the immutable request, including associated documents."""
    try:
        payload = json.loads(document.request_payload_json or "")
        request = _first_item(payload["FeDetReq"]["FECAEDetRequest"])
        expected_ints = {
            "PtoVta": document.pos_number, "CbteTipo": document.cbte_tipo,
            "CbteDesde": document.cbte_number, "CbteHasta": document.cbte_number,
            "Concepto": request["Concepto"], "DocTipo": request["DocTipo"],
            "DocNro": request["DocNro"], "CondicionIVAReceptorId": request["CondicionIVAReceptorId"],
        }
        for field, expected in expected_ints.items():
            if int(result[field]) != int(expected):
                raise ValueError(field)
        for field in ("CbteFch", "MonId"):
            if not request.get(field) or str(result[field]) != str(request[field]):
                raise ValueError(field)
        for field in ("FchServDesde", "FchServHasta", "FchVtoPago"):
            if request.get(field) and str(result[field]) != str(request[field]):
                raise ValueError(field)
        for field in ("ImpTotal", "ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib", "MonCotiz"):
            expected = Decimal(str(request[field]))
            actual = Decimal(str(result[field]))
            if not expected.is_finite() or not actual.is_finite() or actual != expected:
                raise ValueError(field)
        for container, row_name, numeric_fields, text_fields in (
            ("Iva", "AlicIva", ("Id", "BaseImp", "Importe"), ()),
            ("Tributos", "Tributo", ("Id", "BaseImp", "Alic", "Importe"), ("Desc",)),
            ("CbtesAsoc", "CbteAsoc", ("Tipo", "PtoVta", "Nro"), ("Cuit", "CbteFch")),
        ):
            def rows(source):
                group = source.get(container) or {}
                if not isinstance(group, dict):
                    raise ValueError(container)
                values = group.get(row_name) or []
                values = values if isinstance(values, list) else [values]
                converted = []
                for item in values:
                    numbers = tuple(Decimal(str(item[field])) for field in numeric_fields)
                    if any(not value.is_finite() for value in numbers):
                        raise ValueError(container)
                    converted.append(numbers + tuple(str(item[field]) for field in text_fields))
                return sorted(converted)
            if rows(request) != rows(result):
                raise ValueError(container)
        if any(request.get(field) for field in (
            "CanMisMonExt", "Opcionales", "Compradores", "PeriodoAsoc", "Actividades",
        )):
            raise ValueError("unsupported reconciliation fields")
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise FiscalAuthorizationUnknown(
            "Los datos consultados en ARCA no coinciden con la solicitud original o están incompletos. "
            "El intento requiere revisión y no se reenviará automáticamente."
        ) from exc

def _validate_direct_response(document, response, detail):
    try:
        if not isinstance(response, dict) or response.get("Errors"):
            raise ValueError("Errors")
        header = response["FeCabResp"]
        request = _first_item(json.loads(document.request_payload_json)["FeDetReq"]["FECAEDetRequest"])
        for field, expected in {
            "Cuit": document.issuer_cuit, "PtoVta": document.pos_number,
            "CbteTipo": document.cbte_tipo, "CantReg": 1,
        }.items():
            if int(header[field]) != int(expected):
                raise ValueError(field)
        for field in ("Concepto", "DocTipo", "DocNro", "CbteDesde", "CbteHasta"):
            if int(detail[field]) != int(request[field]):
                raise ValueError(field)
        if str(detail["CbteFch"]) != str(request["CbteFch"]):
            raise ValueError("CbteFch")
        if header["Resultado"] != detail["Resultado"]:
            raise ValueError("Resultado")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise FiscalAuthorizationUnknown("La respuesta de ARCA está incompleta o no coincide con la solicitud.") from exc


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _walk_dicts(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _walk_dicts(nested)


def _parameter_ids(response: dict) -> set[int]:
    ids = set()
    for item in _walk_dicts(response):
        raw = item.get("Id")
        try:
            if raw not in (None, ""):
                ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    return ids


def _receiver_condition_ids(response: dict, document_class: str) -> set[int]:
    expected = (document_class or "").strip().upper()
    allowed = set()
    for item in _walk_dicts(response):
        raw_id = item.get("Id")
        raw_class = item.get("Cmp_Clase") or item.get("CmpClase") or item.get("ClaseCmp")
        if raw_id in (None, "") or raw_class in (None, ""):
            continue
        classes = {
            part.strip().upper()
            for part in __import__("re").split(r"[/|,\s]+", str(raw_class))
            if part.strip()
        }
        try:
            condition_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if expected in classes:
            allowed.add(condition_id)
    return allowed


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
        details_json=json.dumps(
            _sanitize_event_details(details or {}),
            ensure_ascii=False,
            default=_json_default,
        ),
    ))


def _sanitize_event_details(value):
    sensitive_markers = (
        "token", "sign", "private", "secret", "password",
        "credential", "certificate", "authorization", "certificado", "clave",
    )
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            normalized_key = str(key).lower().replace("-", "_")
            sanitized[key] = (
                "[REDACTED]"
                if any(marker in normalized_key for marker in sensitive_markers)
                else _sanitize_event_details(item)
            )
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_event_details(item) for item in value]
    if isinstance(value, str):
        sanitized = re.sub(
            r"(?is)-----BEGIN (?:RSA |EC |ENCRYPTED )?PRIVATE KEY-----.*?-----END (?:RSA |EC |ENCRYPTED )?PRIVATE KEY-----",
            "[REDACTED PRIVATE KEY]",
            value,
        )
        sanitized = re.sub(
            r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",
            "Bearer [REDACTED]",
            sanitized,
        )
        sanitized = re.sub(
            r"(?is)(<(?:token|sign|authorization|password|private[_-]?key|access[_-]?token|refresh[_-]?token)\b[^>]*>).*?(</(?:token|sign|authorization|password|private[_-]?key|access[_-]?token|refresh[_-]?token)\s*>)",
            r"\1[REDACTED]\2",
            sanitized,
        )
        sanitized = re.sub(
            r"(?i)([\"']?(?:access[_ -]?token|refresh[_ -]?token|token|sign|authorization|password|secret|private[_ -]?key)[\"']?\s*[:=]\s*[\"']?)([^,;\s\"'}]+)",
            r"\1[REDACTED]",
            sanitized,
        )
        sanitized = re.sub(
            r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
            "[REDACTED JWT]",
            sanitized,
        )
        return sanitized
    return value

def _safe_response_json(value):
    return json.dumps(_sanitize_event_details(value), ensure_ascii=False, default=_json_default)


@contextmanager
def _postgres_issuance_process_guard(db_session, connection_id: int, *, identity=None):
    """Hold a process-visible PostgreSQL lock until the external fiscal call ends."""
    bind = db_session.get_bind()
    if bind.dialect.name != "postgresql":
        yield True
        return

    guard_connection = bind.connect()
    lock_namespace = 1095918401
    acquired = False
    identity_acquired = False
    identity_key = None
    try:
        acquired = bool(guard_connection.execute(
            text("SELECT pg_try_advisory_lock(:namespace, :connection_id)"),
            {"namespace": lock_namespace, "connection_id": int(connection_id)},
        ).scalar())
        guard_connection.commit()
        if not acquired:
            yield False
            return
        try:
            if identity is not None:
                encoded = json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode("ascii")
                identity_key = int.from_bytes(hashlib.sha256(encoded).digest()[:8], "big", signed=True)
                identity_acquired = bool(guard_connection.execute(
                    text("SELECT pg_try_advisory_lock(:identity_key)"), {"identity_key": identity_key},
                ).scalar())
                guard_connection.commit()
            yield identity is None or identity_acquired
        finally:
            identity_unlocked = True
            if identity_acquired:
                identity_unlocked = bool(guard_connection.execute(
                    text("SELECT pg_advisory_unlock(:identity_key)"), {"identity_key": identity_key},
                ).scalar())
            unlocked = bool(guard_connection.execute(
                text("SELECT pg_advisory_unlock(:namespace, :connection_id)"),
                {"namespace": lock_namespace, "connection_id": int(connection_id)},
            ).scalar())
            guard_connection.commit()
            if not unlocked or not identity_unlocked:
                guard_connection.invalidate()
                raise RuntimeError("No se pudo liberar el bloqueo de proceso PostgreSQL de la conexión fiscal.")
    except Exception:
        if acquired:
            guard_connection.invalidate()
        raise
    finally:
        guard_connection.close()


def _record_connection_event(db_session, *, connection, event_type: str, summary: str, details: dict):
    from app import FiscalDocument, FiscalDocumentEvent

    key = details.get("idempotency_key")
    document = None
    if key:
        document = FiscalDocument.query.filter_by(
            company_id=connection.company_id,
            connection_id=connection.id,
            idempotency_key=key,
        ).first()
    db_session.add(FiscalDocumentEvent(
        company_id=connection.company_id,
        connection_id=connection.id,
        fiscal_document_id=document.id if document else None,
        event_type=event_type,
        summary=summary[:500],
        details_json=json.dumps(
            _sanitize_event_details(details),
            ensure_ascii=False,
            default=_json_default,
        ),
    ))


class FiscalAuthorizationService:
    """Authorize one invoice at a time and never blindly repeat an ambiguous request."""

    @staticmethod
    def _acquire_issuance_lock(db_session, *, company_id: int, connection_id: int, idempotency_key: str, reconciliation: bool = False):
        from app import FiscalConnection, FiscalDocument

        connection = FiscalConnection.query.filter_by(
            id=connection_id, company_id=company_id
        ).populate_existing().with_for_update().first()
        if connection is None:
            raise FiscalTenantError("La conexión fiscal dejó de pertenecer a esta empresa.")
        current_key = (connection.issuance_lock_key or "").strip()
        if current_key:
            previous = FiscalDocument.query.filter_by(
                company_id=company_id, idempotency_key=current_key
            ).first()
            if previous is None:
                raise FiscalAuthorizationUnknown(
                    "Hay una preparación de comprobante en curso o interrumpida. "
                    "Contactá a soporte para verificarla antes de liberar el bloqueo."
                )
            elif current_key == idempotency_key:
                if previous.status in {"pending", "unknown"} and not reconciliation:
                    raise FiscalAuthorizationUnknown(
                        "Ya existe un intento fiscal con esta misma clave. Primero debe consultarse con ARCA; no se iniciará otra solicitud."
                    )
                if previous.status not in {"pending", "unknown"}:
                    raise FiscalAuthorizationUnknown(
                        "La clave de idempotencia ya tiene un resultado registrado; no puede iniciar una nueva solicitud."
                    )
            elif previous.status != "rejected":
                raise FiscalAuthorizationUnknown(
                    "Hay una emisión fiscal pendiente o indeterminada para esta empresa. "
                    "Primero debe reconciliarse con ARCA usando la misma clave de idempotencia."
                )
        connection.issuance_lock_key = idempotency_key
        connection.issuance_lock_acquired_at = _utcnow_naive()
        db_session.commit()
        return connection

    @staticmethod
    def _release_issuance_lock(db_session, *, document):
        FiscalAuthorizationService._release_issuance_lock_by_key(
            db_session,
            company_id=document.company_id,
            connection_id=document.connection_id,
            idempotency_key=document.idempotency_key,
        )

    @staticmethod
    def _release_issuance_lock_by_key(db_session, *, company_id: int, connection_id: int, idempotency_key: str):
        from app import FiscalConnection

        connection = FiscalConnection.query.filter_by(
            id=connection_id, company_id=company_id,
            issuance_lock_key=idempotency_key,
        ).with_for_update().first()
        if connection is not None:
            connection.issuance_lock_key = None
            connection.issuance_lock_acquired_at = None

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
        connection_id: int | None = None,
        wsaa_client=None,
        wsfe_client_factory=None,
    ):
        from app import FiscalConnection
        _, selected = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=False
        )
        # Hold the selected profile row through the preflight phase. A profile
        # switch takes the same row locks and cannot race a pending authorization.
        connection = FiscalConnection.query.filter_by(
            id=selected.id, company_id=company_id
        ).populate_existing().with_for_update().first()
        if connection is None:
            raise FiscalTenantError("El perfil fiscal dejó de pertenecer a esta empresa.")
        if connection_id is None and not connection.is_selected:
            current_selected = FiscalConnection.query.filter_by(
                company_id=company_id, is_selected=True
            ).first()
            if current_selected is not None and current_selected.id != connection.id:
                raise FiscalConfigurationError(
                    "El perfil de emisión cambió antes de iniciar el comprobante. Reintentá con el perfil seleccionado."
                )
        identity = (connection.issuer_cuit, connection.environment, int(pos_number), int(cbte_tipo))
        with _postgres_issuance_process_guard(db_session, connection.id, identity=identity) as acquired:
            if not acquired:
                raise FiscalAuthorizationUnknown(
                    "Ya hay un proceso emitiendo o conciliando comprobantes en esta conexión fiscal."
                )
            return FiscalAuthorizationService._authorize_locked(
                db_session,
                company_id=company_id,
                connection_id=connection.id,
                pos_number=pos_number,
                cbte_tipo=cbte_tipo,
                payload=payload,
                idempotency_key=idempotency_key,
                source_type=source_type,
                source_id=source_id,
                branch_id=branch_id,
                total_amount=total_amount,
                wsaa_client=wsaa_client,
                wsfe_client_factory=wsfe_client_factory,
            )

    @staticmethod
    def recover_interrupted_issuance(
        db_session,
        *,
        company_id: int,
        actor_user_id: int,
        connection_id: int | None = None,
        wsaa_client=None,
        wsfe_client_factory=None,
    ):
        from app import FiscalConnection, FiscalDocument

        bind = db_session.get_bind()
        if bind.dialect.name != "postgresql":
            raise FiscalConfigurationError(
                "La recuperación segura requiere PostgreSQL y no está disponible en SQLite."
            )
        _company, configured = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=False
        )
        pending = FiscalDocument.query.filter_by(
            company_id=company_id, connection_id=configured.id, idempotency_key=configured.issuance_lock_key,
        ).first() if configured.issuance_lock_key else None
        identity = (pending.issuer_cuit, pending.environment, pending.pos_number, pending.cbte_tipo) if pending else None
        with _postgres_issuance_process_guard(db_session, configured.id, identity=identity) as acquired:
            if not acquired:
                connection = FiscalConnection.query.filter_by(
                    id=configured.id, company_id=company_id,
                ).first()
                if connection is not None:
                    _record_connection_event(
                        db_session,
                        connection=connection,
                        event_type="recovery_blocked_active_process",
                        summary="Se rechazó recuperar el bloqueo porque un proceso fiscal mantiene activo el lock PostgreSQL.",
                        details={"operator_user_id": int(actor_user_id), "process_active": True},
                    )
                    db_session.commit()
                return {"status": "process_active", "document": None}

            connection = FiscalConnection.query.filter_by(
                id=configured.id, company_id=company_id,
            ).populate_existing().with_for_update().first()
            if connection is None:
                raise FiscalTenantError("La conexión fiscal dejó de pertenecer a esta empresa.")

            key = (connection.issuance_lock_key or "").strip()
            if not key:
                _record_connection_event(
                    db_session,
                    connection=connection,
                    event_type="recovery_no_lock",
                    summary="Un administrador solicitó verificar la conexión y no había un bloqueo fiscal durable.",
                    details={"operator_user_id": int(actor_user_id), "process_active": False},
                )
                db_session.commit()
                return {"status": "no_lock", "document": None}

            document = FiscalDocument.query.filter_by(
                company_id=company_id,
                connection_id=connection.id,
                idempotency_key=key,
            ).with_for_update().first()
            if document is None:
                _record_connection_event(
                    db_session,
                    connection=connection,
                    event_type="recovery_missing_attempt",
                    summary="No se liberó el bloqueo: no existe un intento persistido que permita consultar su comprobante en ARCA.",
                    details={
                        "operator_user_id": int(actor_user_id),
                        "process_active": False,
                        "idempotency_key": key,
                        "result": "unknown",
                    },
                )
                db_session.commit()
                return {"status": "unknown_missing_attempt", "document": None}

            if document.status == "authorized":
                if len(str(document.cae or "")) != 14 or not document.cae_due_date:
                    _record_event(
                        db_session, document=document, event_type="recovery_invalid_authorized_record",
                        summary="No se liberó el bloqueo: el estado autorizado carece de CAE/vencimiento válidos.",
                        details={"operator_user_id": int(actor_user_id), "result": "unknown"},
                    )
                    db_session.commit()
                    return {"status": "unknown", "document": document}
                FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
                _record_event(
                    db_session, document=document, event_type="recovery_confirmed_authorized",
                    summary="Se verificó un intento ya autorizado y se liberó el bloqueo durable.",
                    details={"operator_user_id": int(actor_user_id), "result": "authorized"},
                )
                db_session.commit()
                return {"status": "authorized", "document": document}

            if document.status == "rejected":
                FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
                _record_event(
                    db_session, document=document, event_type="recovery_confirmed_rejected",
                    summary="Se verificó un intento rechazado previamente y se liberó el bloqueo durable.",
                    details={"operator_user_id": int(actor_user_id), "result": "rejected"},
                )
                db_session.commit()
                return {"status": "rejected", "document": document}

            if document.status not in {"pending", "unknown"}:
                _record_event(
                    db_session, document=document, event_type="recovery_unrecognized_state",
                    summary="No se liberó el bloqueo: el estado fiscal persistido no es recuperable automáticamente.",
                    details={
                        "operator_user_id": int(actor_user_id),
                        "result": "unknown",
                        "document_status": document.status,
                    },
                )
                db_session.commit()
                return {"status": "unknown", "document": document}

            document.status = "unknown"
            document.updated_at = _utcnow_naive()
            _record_event(
                db_session, document=document, event_type="recovery_started",
                summary="Administrador inició conciliación de un intento fiscal sin proceso activo.",
                details={
                    "operator_user_id": int(actor_user_id),
                    "process_active": False,
                    "idempotency_key": key,
                    "cbte_tipo": document.cbte_tipo,
                    "pos_number": document.pos_number,
                    "cbte_number": document.cbte_number,
                },
            )
            db_session.commit()

            try:
                resolve_connection(
                    company_id=company_id, connection_id=connection.id, require_ready=True
                )
                credentials = load_credentials(company_id=company_id, connection_id=connection.id)
                ticket = get_or_refresh_ticket(
                    db_session,
                    company_id=company_id,
                    connection=connection,
                    credentials=credentials,
                    wsaa_client=wsaa_client or WSAAClient(),
                )
                auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
                factory = wsfe_client_factory or (lambda env: WSFEv1Client(environment=env))
                client = factory(connection.environment)
                response = client.consult_document(
                    auth=auth,
                    pos_number=document.pos_number,
                    cbte_tipo=document.cbte_tipo,
                    cbte_number=document.cbte_number,
                )
                result = _extract_result(response)
                if result.get("Resultado") == "A" and (result.get("CAE") or result.get("CodAutorizacion")):
                    _validate_consulted_document(document, result)
                    FiscalAuthorizationService._mark_authorized(
                        db_session, document, result, response=response,
                    )
                    _record_event(
                        db_session, document=document, event_type="recovery_confirmed_authorized",
                        summary="ARCA confirmó la autorización; se persistieron CAE, vencimiento y el resultado de recuperación.",
                        details={"operator_user_id": int(actor_user_id), "result": "authorized"},
                    )
                    db_session.commit()
                    return {"status": "authorized", "document": document}
                if result.get("Resultado") == "R":
                    _validate_consulted_document(document, result)
                    document.status = "rejected"
                    document.result_code = "R"
                    document.response_summary_json = _safe_response_json(response)
                    _record_event(
                        db_session, document=document, event_type="recovery_confirmed_rejected",
                        summary="ARCA confirmó el rechazo; se conservó la respuesta original de consulta.",
                        details={
                            "operator_user_id": int(actor_user_id),
                            "result": "rejected",
                            "response": response,
                        },
                    )
                    FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
                    db_session.commit()
                    return {"status": "rejected", "document": document}
            except (FiscalError, OSError, ValueError, TypeError, KeyError) as exc:
                db_session.rollback()
                document = FiscalDocument.query.filter_by(
                    company_id=company_id, connection_id=connection.id, idempotency_key=key,
                ).with_for_update().first()
                if document is not None and document.status in {"pending", "unknown"}:
                    document.status = "unknown"
                    document.updated_at = _utcnow_naive()
                    _record_event(
                        db_session, document=document, event_type="recovery_indeterminate",
                        summary="La consulta de recuperación no fue concluyente; el bloqueo permanece activo.",
                        details={
                            "operator_user_id": int(actor_user_id),
                            "result": "unknown",
                            "error_type": type(exc).__name__,
                        },
                    )
                    db_session.commit()
                    return {"status": "unknown", "document": document}
                raise

            document.status = "unknown"
            document.updated_at = _utcnow_naive()
            _record_event(
                db_session, document=document, event_type="recovery_indeterminate",
                summary="La consulta ARCA fue incompleta o no coincidió; el bloqueo permanece activo.",
                details={
                    "operator_user_id": int(actor_user_id),
                    "result": "unknown",
                    "response": response,
                },
            )
            db_session.commit()
            return {"status": "unknown", "document": document}

    @staticmethod
    def _authorize_locked(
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
        connection_id: int | None = None,
        wsaa_client=None,
        wsfe_client_factory=None,
    ):
        from app import FiscalConnection, FiscalDocument, FiscalDocumentEvent, FiscalPointOfSale

        key = (idempotency_key or "").strip()
        if not key or len(key) > 128:
            raise FiscalAuthorizationError("Se requiere una clave de idempotencia de hasta 128 caracteres.")
        company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )
        issuer_cuit = connection.issuer_cuit
        connection_identity = (connection.mode, connection.environment, connection.issuer_cuit, connection.operator_cuit, connection.status)
        # A sale/source can only be invoiced once for the same tenant CUIT
        # and ARCA environment, regardless of which credential profile is used.
        source_document = None
        if source_id is not None and (source_type or "sale") == "sale":
            source_document = FiscalDocument.query.filter(
                FiscalDocument.company_id == company_id,
                FiscalDocument.issuer_cuit == issuer_cuit,
                FiscalDocument.environment == connection.environment,
                FiscalDocument.source_type == (source_type or "sale")[:24],
                FiscalDocument.source_id == source_id,
                FiscalDocument.status.in_({"authorized", "pending", "unknown"}),
            ).order_by(FiscalDocument.id.desc()).first()
        existing = FiscalDocument.query.filter_by(company_id=company_id, idempotency_key=key).first()
        if source_document is not None and (
            source_document.connection_id != connection.id
            or source_document.idempotency_key != key
        ):
            if source_document.status == "authorized":
                return source_document
            raise FiscalAuthorizationUnknown(
                "Esta operación ya tiene un intento fiscal pendiente o indeterminado en otro perfil. "
                "Conciliá el comprobante con el perfil que originó el intento antes de continuar."
            )
        if existing is not None and (
            existing.connection_id != connection.id
            or existing.environment != connection.environment
            or existing.issuer_cuit != issuer_cuit
            or existing.pos_number != int(pos_number)
            or existing.cbte_tipo != int(cbte_tipo)
            or existing.source_type != (source_type or "sale")[:24]
            or existing.source_id != source_id
        ):
            raise FiscalTenantError("La clave de idempotencia ya está asociada a otro origen fiscal de esta empresa.")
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
            FiscalAuthorizationService._acquire_issuance_lock(
                db_session, company_id=company_id, connection_id=connection.id,
                idempotency_key=key, reconciliation=True,
            )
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
                _validate_consulted_document(existing, result)
                FiscalAuthorizationService._mark_authorized(db_session, existing, result, response=consult)
                return existing
            if result.get("Resultado") == "R":
                _validate_consulted_document(existing, result)
                existing.status = "rejected"
                existing.result_code = "R"
                existing.response_summary_json = _safe_response_json(consult)
                _record_event(
                    db_session, document=existing, event_type="reconciled_rejected",
                    summary="ARCA informó rechazo al consultar el comprobante.",
                    details={"response": consult},
                )
                FiscalAuthorizationService._release_issuance_lock(db_session, document=existing)
                db_session.commit()
                return existing
            raise FiscalAuthorizationUnknown(
                "ARCA todavía no confirma el comprobante. Se conservó el intento y no se enviará otra vez automáticamente."
            )

        # Own and delegated profiles share ARCA's numbering sequence. An unresolved
        # attempt through either profile (or another tenant with the same issuer CUIT)
        # blocks a new number until it is reconciled.
        unresolved_identity_attempt = FiscalDocument.query.filter(
            FiscalDocument.issuer_cuit == issuer_cuit,
            FiscalDocument.environment == connection.environment,
            FiscalDocument.pos_number == int(pos_number),
            FiscalDocument.cbte_tipo == int(cbte_tipo),
            FiscalDocument.status.in_({"pending", "unknown"}),
        ).first()
        if unresolved_identity_attempt is not None:
            raise FiscalAuthorizationUnknown(
                "Existe un comprobante pendiente o indeterminado para esta CUIT, ambiente, punto de venta y tipo. "
                "Conciliá ese intento antes de emitir desde otro perfil."
            )

        if branch_id is not None:
            from app import Branch
            if Branch.query.filter_by(id=branch_id, company_id=company_id, active=True).first() is None:
                raise FiscalTenantError("La sucursal indicada no pertenece a esta empresa o está inactiva.")
        pos = FiscalPointOfSale.query.filter_by(
            company_id=company_id, connection_id=connection.id, pos_number=int(pos_number), active=True
        ).first()
        if pos is None:
            raise FiscalConfigurationError("El punto de venta ARCA no está registrado y activo para esta empresa.")

        try:
            normalized = validate_invoice_request(payload)
        except FiscalAuthorizationError:
            raise
        header = normalized["FeCabReq"]
        detail = normalized["FeDetReq"]["FECAEDetRequest"][0]
        stored_payload = dict(normalized)
        for presentation_key in ("receiver", "issuer", "presentation", "totals"):
            value = payload.get(presentation_key)
            if isinstance(value, dict):
                stored_payload[presentation_key] = value
        amount = Decimal(str(total_amount))
        detail_total = Decimal(str(detail["ImpTotal"]))
        if amount < 0 or abs(amount - detail_total) > Decimal("0.02"):
            raise FiscalAuthorizationError("El total persistido de la venta no coincide con ImpTotal del pedido fiscal.")
        if int(header.get("PtoVta", -1)) != int(pos_number) or int(header.get("CbteTipo", -1)) != int(cbte_tipo):
            raise FiscalAuthorizationError("El punto de venta y el tipo de comprobante del pedido no coinciden con los parámetros de emisión.")
        if branch_id is not None and pos.branch_id not in (None, branch_id):
            raise FiscalConfigurationError("El punto de venta seleccionado está asignado a otra sucursal.")
        if branch_id is not None and pos.branch_id is None:
            raise FiscalConfigurationError("El punto de venta no está asignado a la sucursal de la venta.")

        # Obtain a valid short-lived ticket before acquiring the durable invoice-number lock.
        # These steps cannot create a fiscal document and should not strand the tenant lock.
        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        wsaa = wsaa_client or WSAAClient()
        ticket = get_or_refresh_ticket(
            db_session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=wsaa,
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": issuer_cuit}
        factory = wsfe_client_factory or (lambda env: WSFEv1Client(environment=env))
        client = factory(connection.environment)

        # Validate recipient IVA condition and VAT rate IDs against ARCA's own
        # reference tables before reserving an invoice number.
        condition_method = getattr(client, "receiver_iva_conditions", None)
        if not callable(condition_method):
            raise FiscalConfigurationError("El cliente WSFEv1 no permite validar condiciones IVA del receptor.")
        document_class_by_type = {
            1: "A", 2: "A", 3: "A",
            6: "B", 7: "B", 8: "B",
            11: "C", 12: "C", 13: "C",
        }
        document_class = document_class_by_type.get(int(cbte_tipo), "")
        conditions_response = condition_method(auth=auth, document_class=document_class)
        allowed_conditions = _receiver_condition_ids(conditions_response, document_class)
        receiver_condition = int(detail["CondicionIVAReceptorId"])
        if receiver_condition not in allowed_conditions:
            raise FiscalAuthorizationError(
                "La condición frente al IVA seleccionada no está habilitada por ARCA para este tipo de comprobante."
            )
        if int(cbte_tipo) not in {11, 12, 13}:
            vat_rows = detail.get("Iva") or {}
            vat_items = vat_rows.get("AlicIva") if isinstance(vat_rows, dict) else None
            if isinstance(vat_items, dict):
                vat_items = [vat_items]
            if not isinstance(vat_items, list):
                vat_items = []
            if vat_items:
                rate_method = getattr(client, "available_vat_rates", None)
                if not callable(rate_method):
                    raise FiscalConfigurationError("El cliente WSFEv1 no permite validar alícuotas IVA.")
                allowed_rate_ids = _parameter_ids(rate_method(auth=auth))
                requested_rate_ids = {int(item.get("Id")) for item in vat_items if item.get("Id") not in (None, "")}
                if not requested_rate_ids.issubset(allowed_rate_ids):
                    raise FiscalAuthorizationError("El pedido contiene una alícuota IVA que no figura en la tabla vigente de ARCA.")

        FiscalAuthorizationService._acquire_issuance_lock(
            db_session, company_id=company_id, connection_id=connection.id, idempotency_key=key
        )
        current_identity = (connection.mode, connection.environment, connection.issuer_cuit, connection.operator_cuit, connection.status)
        if current_identity != connection_identity:
            FiscalAuthorizationService._release_issuance_lock_by_key(
                db_session, company_id=company_id, connection_id=connection.id, idempotency_key=key
            )
            db_session.commit()
            raise FiscalConfigurationError("La conexión fiscal cambió durante la preparación; iniciá nuevamente la emisión.")
        # A concurrent request may have completed while this request was
        # waiting for the connection row. Recheck under the durable lock.
        concurrent = FiscalDocument.query.filter_by(company_id=company_id, idempotency_key=key).first()
        if concurrent is None and source_id is not None:
            concurrent = FiscalDocument.query.filter(
                FiscalDocument.company_id == company_id,
                FiscalDocument.connection_id == connection.id,
                FiscalDocument.environment == connection.environment,
                FiscalDocument.issuer_cuit == issuer_cuit,
                FiscalDocument.source_type == (source_type or "sale")[:24],
                FiscalDocument.source_id == source_id,
                FiscalDocument.status.in_({"authorized", "pending", "unknown"}),
            ).first()
        if concurrent is not None:
            locked = FiscalConnection.query.filter_by(id=connection.id, company_id=company_id).with_for_update().first()
            if concurrent.status in {"pending", "unknown"}:
                locked.issuance_lock_key = concurrent.idempotency_key
                db_session.commit()
                raise FiscalAuthorizationUnknown("Ya existe un intento pendiente para esta venta; debe conciliarse con ARCA.")
            FiscalAuthorizationService._release_issuance_lock_by_key(
                db_session, company_id=company_id, connection_id=connection.id, idempotency_key=key
            )
            db_session.commit()
            if concurrent.idempotency_key == key:
                return concurrent
            raise FiscalAuthorizationError("La venta ya tiene un comprobante autorizado.")
        # Querying the current ARCA sequence is safe to repeat; release the lock if it fails.
        try:
            locked = FiscalConnection.query.filter_by(id=connection.id, company_id=company_id).with_for_update().first()
            if locked is None:
                raise FiscalTenantError("La conexión fiscal dejó de pertenecer a esta empresa.")
            last_result = client.last_authorized(auth=auth, pos_number=int(pos_number), cbte_tipo=int(cbte_tipo))
            last_number = _last_authorized_number(last_result)
        except Exception:
            db_session.rollback()
            FiscalAuthorizationService._release_issuance_lock_by_key(
                db_session, company_id=company_id, connection_id=connection.id, idempotency_key=key
            )
            db_session.commit()
            raise
        next_number = last_number + 1
        detail["CbteDesde"] = next_number
        detail["CbteHasta"] = next_number
        normalized["FeCabReq"]["CantReg"] = 1
        fingerprint = _fingerprint({
            "issuer_cuit": issuer_cuit, "environment": connection.environment,
            "pos_number": int(pos_number), "cbte_tipo": int(cbte_tipo), "payload": normalized,
        })
        prior_number_document = FiscalDocument.query.filter(
            FiscalDocument.status != "rejected",
        ).filter_by(
            issuer_cuit=issuer_cuit, environment=connection.environment, cbte_tipo=int(cbte_tipo),
            pos_number=int(pos_number), cbte_number=next_number,
        ).first()
        if prior_number_document is not None:
            if prior_number_document.company_id == company_id and prior_number_document.connection_id == connection.id:
                locked.issuance_lock_key = prior_number_document.idempotency_key
            else:
                FiscalAuthorizationService._release_issuance_lock_by_key(
                    db_session, company_id=company_id, connection_id=connection.id, idempotency_key=key
                )
            db_session.commit()
            raise FiscalAuthorizationUnknown(
                "El próximo número ya tiene un intento previo sin rechazo confirmado. Reconciliá ese comprobante antes de continuar."
            )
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
            request_payload_json=json.dumps(stored_payload, ensure_ascii=False, default=_json_default),
        )
        db_session.add(document)
        db_session.flush()
        _record_event(
            db_session, document=document, event_type="authorization_started",
            summary="Solicitud de CAE preparada y numeración consultada a ARCA.",
            details={
                "pos_number": int(pos_number), "cbte_tipo": int(cbte_tipo),
                "cbte_number": next_number, "request_fingerprint": fingerprint,
                "request_payload": stored_payload,
            },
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
                    _validate_consulted_document(document, result)
                    FiscalAuthorizationService._mark_authorized(db_session, document, result, response=consult)
                    return document
                if result.get("Resultado") == "R":
                    _validate_consulted_document(document, result)
                    document.status = "rejected"
                    document.result_code = "R"
                    document.response_summary_json = _safe_response_json(consult)
                    _record_event(
                        db_session, document=document, event_type="reconciled_rejected",
                        summary="ARCA confirmó el rechazo al consultar el comprobante.",
                        details={"response": consult},
                    )
                    FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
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

        detail_container = response.get("FeDetResp") if isinstance(response, dict) else None
        details = _first_item(detail_container.get("FECAEDetResponse")) if isinstance(detail_container, dict) else {}
        # Depending on the WSDL serializer, the authorization detail is nested under FeDetResp.
        result_code = str(details.get("Resultado") or "").upper()
        try:
            _validate_direct_response(document, response, details)
        except FiscalAuthorizationUnknown:
            document.status = "unknown"
            document.response_summary_json = _safe_response_json(response)
            _record_event(
                db_session, document=document, event_type="authorization_unclassified",
                summary="La respuesta de ARCA está incompleta o no coincide con la solicitud.",
                details={"response": response},
            )
            db_session.commit()
            raise
        if result_code == "A" and details.get("CAE"):
            FiscalAuthorizationService._mark_authorized(db_session, document, details, response=response)
            return document
        if result_code == "R":
            document.status = "rejected"
            document.result_code = "R"
            document.response_summary_json = _safe_response_json(response)
            _record_event(
                db_session, document=document, event_type="authorization_rejected",
                summary="ARCA rechazó el comprobante.",
                details={"result": "R", "response": response},
            )
            FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
            db_session.commit()
            return document

        document.status = "unknown"
        document.response_summary_json = _safe_response_json(response)
        _record_event(
            db_session, document=document, event_type="authorization_unclassified",
            summary="La respuesta de ARCA no permitió clasificar el resultado.",
            details={"response": response},
        )
        db_session.commit()
        raise FiscalAuthorizationUnknown("La respuesta de ARCA no confirmó aprobación ni rechazo; no se reintentará automáticamente.")

    @staticmethod
    def _mark_authorized(db_session, document, result: dict, *, response: dict | None = None):
        cae = str(result.get("CAE") or result.get("CodAutorizacion") or "").strip()
        due_date = _parse_date(result.get("CAEFchVto") or result.get("FchVto"))
        if len(cae) != 14 or not cae.isdigit() or due_date is None:
            document.status = "unknown"
            document.result_code = str(result.get("Resultado") or "A")[:8]
            document.response_summary_json = _safe_response_json(
                response if response is not None else {
                    "result": document.result_code,
                    "error": "ARCA respondió sin un CAE válido o una fecha de vencimiento válida.",
                }
            )
            _record_event(
                db_session, document=document, event_type="authorization_response_invalid",
                summary="La respuesta indicó autorización pero no incluyó un CAE válido y vencimiento válido; requiere revisión.",
            )
            db_session.commit()
            raise FiscalAuthorizationUnknown(
                "ARCA devolvió una respuesta sin un CAE válido o su vencimiento. Se conservó el intento para conciliación; no se generará un comprobante nuevo."
            )
        document.status = "authorized"
        document.result_code = str(result.get("Resultado") or "A")[:8]
        document.cae = cae
        document.cae_due_date = due_date
        document.authorized_at = _utcnow_naive()
        document.response_summary_json = _safe_response_json(response if response is not None else {
            "result": document.result_code,
            "cae_due_date": result.get("CAEFchVto") or result.get("FchVto"),
            "observations": _extract_observations(result),
        })
        _record_event(
            db_session, document=document, event_type="authorization_approved",
            summary="ARCA autorizó el comprobante y asignó CAE.",
            details={"cae_last4": (document.cae or "")[-4:], "response": response},
        )
        FiscalAuthorizationService._release_issuance_lock(db_session, document=document)
        db_session.commit()
