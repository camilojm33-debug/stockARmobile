"""Tenant-scoped ARCA connection and credential lifecycle."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from .certificates import inspect_certificate, normalize_cuit
from .credential_vault import decrypt_secret, encrypt_secret
from .exceptions import FiscalConfigurationError, FiscalCredentialError, FiscalTenantError


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def configure_connection(db_session, *, company, user_id: int | None, mode: str, environment: str):
    from app import FiscalAuthTicket, FiscalConnection, FiscalCredential, FiscalDocument, FiscalPointOfSale

    normalized_mode = (mode or "").strip().lower()
    normalized_environment = (environment or "").strip().lower()
    if normalized_mode not in {"own", "delegated"}:
        raise FiscalConfigurationError("El modo fiscal debe ser own o delegated.")
    if normalized_environment not in {"homologacion", "produccion"}:
        raise FiscalConfigurationError("El ambiente debe ser homologacion o produccion.")
    issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
    operator_cuit = None
    if normalized_mode == "delegated":
        raw_operator = os.environ.get("ARCA_OPERATOR_CUIT")
        if not raw_operator:
            raise FiscalConfigurationError("Falta configurar ARCA_OPERATOR_CUIT para habilitar el modo delegado.")
        operator_cuit = normalize_cuit(raw_operator)
        if operator_cuit == issuer_cuit:
            raise FiscalConfigurationError("La CUIT operadora debe ser distinta de la CUIT emisora.")

    connection = FiscalConnection.query.filter_by(company_id=company.id).with_for_update().first()
    if connection is None:
        connection = FiscalConnection(company_id=company.id)
        db_session.add(connection)
        configuration_changed = True
    else:
        configuration_changed = any((
            connection.mode != normalized_mode,
            connection.environment != normalized_environment,
            connection.issuer_cuit != issuer_cuit,
            connection.operator_cuit != operator_cuit,
        ))
        if configuration_changed:
            pending_document = FiscalDocument.query.filter(
                FiscalDocument.company_id == company.id,
                FiscalDocument.connection_id == connection.id,
                FiscalDocument.status.in_({"pending", "unknown"}),
            ).first()
            if pending_document is not None:
                raise FiscalConfigurationError(
                    "No se puede cambiar CUIT, modalidad o ambiente mientras haya un comprobante pendiente/indeterminado. Primero conciliá el resultado con ARCA."
                )
            # Credentials and WSAA tickets are bound to the prior issuer/operator/environment.
            db_session.query(FiscalAuthTicket).filter_by(company_id=company.id, connection_id=connection.id).delete(synchronize_session=False)
            db_session.query(FiscalCredential).filter_by(company_id=company.id, connection_id=connection.id).delete(synchronize_session=False)
            db_session.query(FiscalPointOfSale).filter_by(company_id=company.id, connection_id=connection.id).update(
                {"active": False, "branch_id": None}, synchronize_session=False
            )
            connection.delegation_confirmed_at = None
            connection.issuance_lock_key = None
            connection.issuance_lock_acquired_at = None

    connection.mode = normalized_mode
    connection.environment = normalized_environment
    connection.issuer_cuit = issuer_cuit
    connection.operator_cuit = operator_cuit
    connection.service_name = "wsfe"
    if configuration_changed:
        connection.status = "pending_credentials"
    connection.created_by_user_id = user_id
    connection.updated_at = _utcnow_naive()
    db_session.flush()
    return connection


def expected_certificate_cuit(connection) -> str:
    if connection.mode == "own":
        return normalize_cuit(connection.issuer_cuit)
    if connection.mode == "delegated":
        if not connection.operator_cuit:
            raise FiscalConfigurationError("La conexión delegada no tiene CUIT operadora configurada.")
        return normalize_cuit(connection.operator_cuit)
    raise FiscalConfigurationError("Modo fiscal desconocido.")


def store_credentials(db_session, *, company_id: int, connection_id: int, certificate_pem: str, private_key_pem: str):
    from app import FiscalConnection, FiscalCredential

    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company_id).with_for_update().first()
    if connection is None:
        raise FiscalTenantError("La conexión fiscal no pertenece a esta empresa.")
    from app import FiscalDocument
    pending_document = FiscalDocument.query.filter(
        FiscalDocument.company_id == company_id,
        FiscalDocument.connection_id == connection.id,
        FiscalDocument.status.in_({"pending", "unknown"}),
    ).first()
    if pending_document is not None:
        raise FiscalConfigurationError(
            "No se puede reemplazar el certificado mientras haya un comprobante pendiente/indeterminado. Primero conciliá el CAE con ARCA."
        )
    expected_cuit = expected_certificate_cuit(connection)
    inspected = inspect_certificate(certificate_pem, private_key_pem, expected_cuit=expected_cuit)
    # A changed certificate invalidates the previous WSAA ticket cache.
    from app import FiscalAuthTicket
    db_session.query(FiscalAuthTicket).filter_by(company_id=company_id, connection_id=connection.id).delete(synchronize_session=False)
    encrypted_certificate, key_version = encrypt_secret(inspected["certificate_pem"])
    encrypted_private_key, private_key_version = encrypt_secret(inspected["private_key_pem"])
    if key_version != private_key_version:
        raise FiscalConfigurationError("La versión de cifrado cambió durante el alta de credenciales.")

    row = FiscalCredential.query.filter_by(company_id=company_id, connection_id=connection.id).first()
    values = {
        "encrypted_certificate": encrypted_certificate,
        "encrypted_private_key": encrypted_private_key,
        "key_version": key_version,
        "certificate_fingerprint": inspected["fingerprint"],
        "certificate_subject": inspected["subject"],
        "certificate_cuit": inspected["cuit"],
        "certificate_serial": inspected["serial"],
        "certificate_not_before": inspected["not_before"],
        "certificate_not_after": inspected["not_after"],
        "updated_at": _utcnow_naive(),
    }
    if row is None:
        row = FiscalCredential(company_id=company_id, connection_id=connection.id, **values)
        db_session.add(row)
    else:
        for key, value in values.items():
            setattr(row, key, value)

    if connection.mode == "delegated" and connection.delegation_confirmed_at is None:
        connection.status = "pending_delegation"
    else:
        connection.status = "ready"
    db_session.flush()
    return row


def confirm_delegation(db_session, *, company_id: int, connection_id: int):
    from app import FiscalConnection, FiscalCredential

    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company_id).with_for_update().first()
    if connection is None:
        raise FiscalTenantError("La conexión fiscal no pertenece a esta empresa.")
    if connection.mode != "delegated":
        raise FiscalConfigurationError("La confirmación de delegación solo aplica al modo delegado.")
    if not connection.operator_cuit:
        raise FiscalConfigurationError("No se configuró la CUIT operadora.")
    credentials = FiscalCredential.query.filter_by(company_id=company_id, connection_id=connection.id).first()
    if credentials is None:
        raise FiscalConfigurationError("Primero cargá y validá el certificado de la CUIT operadora.")
    connection.delegation_confirmed_at = datetime.utcnow()
    connection.status = "ready"
    db_session.flush()
    return connection


def resolve_connection(*, company_id: int, require_ready: bool = True):
    from app import Company, FiscalConnection, FiscalCredential

    company = Company.query.filter_by(id=company_id).first()
    if company is None:
        raise FiscalTenantError("Empresa inexistente.")
    connection = FiscalConnection.query.filter_by(company_id=company.id).first()
    if connection is None:
        raise FiscalConfigurationError("La empresa todavía no configuró una conexión ARCA.")
    issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
    if issuer_cuit != connection.issuer_cuit:
        raise FiscalConfigurationError("La CUIT fiscal de la empresa cambió. Revisá la conexión antes de emitir.")
    if connection.mode == "delegated" and not connection.delegation_confirmed_at:
        raise FiscalConfigurationError("La delegación formal todavía no fue confirmada.")
    if require_ready and connection.status != "ready":
        raise FiscalConfigurationError("La conexión ARCA todavía no está lista.")
    if require_ready and not FiscalCredential.query.filter_by(company_id=company.id, connection_id=connection.id).first():
        raise FiscalConfigurationError("La conexión ARCA no tiene credenciales cargadas.")
    return company, connection


def load_credentials(*, company_id: int, connection_id: int):
    from app import FiscalConnection, FiscalCredential

    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company_id).first()
    if connection is None:
        raise FiscalTenantError("La conexión fiscal no pertenece a esta empresa.")
    row = FiscalCredential.query.filter_by(connection_id=connection.id, company_id=company_id).first()
    if row is None:
        raise FiscalCredentialError("La conexión no tiene credenciales fiscales cargadas.")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if row.certificate_not_after <= now or row.certificate_not_before > now:
        raise FiscalCredentialError("El certificado fiscal no está vigente.")
    certificate = decrypt_secret(row.encrypted_certificate, row.key_version)
    private_key = decrypt_secret(row.encrypted_private_key, row.key_version)
    # Revalidate on every load so a corrupt or mismatched stored pair fails closed.
    inspect_certificate(certificate, private_key, expected_cuit=expected_certificate_cuit(connection))
    return {"certificate_pem": certificate, "private_key_pem": private_key, "fingerprint": row.certificate_fingerprint, "key_version": row.key_version}


def get_or_refresh_ticket(db_session, *, company_id: int, connection, credentials: dict, wsaa_client):
    from app import FiscalAuthTicket

    now = datetime.utcnow()
    ticket = FiscalAuthTicket.query.filter_by(
        company_id=company_id,
        connection_id=connection.id,
        environment=connection.environment,
        service_name=connection.service_name,
    ).with_for_update().first()
    if ticket and ticket.expires_at > now + timedelta(minutes=5):
        return {
            "token": decrypt_secret(ticket.encrypted_token, ticket.key_version).decode("utf-8"),
            "sign": decrypt_secret(ticket.encrypted_sign, ticket.key_version).decode("utf-8"),
            "expires_at": ticket.expires_at,
        }

    fresh = wsaa_client.login(
        certificate_pem=credentials["certificate_pem"],
        private_key_pem=credentials["private_key_pem"],
        environment=connection.environment,
        service=connection.service_name,
    )
    token_cipher, version_a = encrypt_secret(fresh["token"])
    sign_cipher, version_b = encrypt_secret(fresh["sign"])
    if version_a != version_b:
        raise FiscalConfigurationError("La versión de cifrado cambió durante la renovación del ticket WSAA.")
    if ticket is None:
        ticket = FiscalAuthTicket(
            company_id=company_id,
            connection_id=connection.id,
            environment=connection.environment,
            service_name=connection.service_name,
            encrypted_token=token_cipher,
            encrypted_sign=sign_cipher,
            key_version=version_a,
            expires_at=fresh["expires_at"],
        )
        db_session.add(ticket)
    else:
        ticket.encrypted_token = token_cipher
        ticket.encrypted_sign = sign_cipher
        ticket.key_version = version_a
        ticket.expires_at = fresh["expires_at"]
        ticket.created_at = now
    db_session.flush()
    return fresh
