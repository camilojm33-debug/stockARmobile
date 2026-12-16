"""Tenant-scoped ARCA connection and credential lifecycle."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from .certificates import inspect_certificate, normalize_cuit
from .credential_vault import decrypt_secret, encrypt_secret
from .exceptions import FiscalConfigurationError, FiscalCredentialError, FiscalTenantError


def _utcnow_naive():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _production_enabled():
    return (os.environ.get("ARCA_PRODUCTION_ENABLED") or "").strip().lower() in {"1", "true", "yes"}


def get_point_of_sale_readiness(*, company_id: int, connection_id: int, export: bool = False) -> dict:
    """Require exactly one active ARCA point for each active company branch.

    Companies without branch records retain the legacy single-unassigned-POS
    workflow. This diagnostic is read-only and never changes ARCA or local POS.
    """
    from app import Branch, FiscalPointOfSale, FiscalExportPointOfSale

    point_model = FiscalExportPointOfSale if export else FiscalPointOfSale
    branch_rows = (
        Branch.query.filter_by(company_id=company_id)
        .order_by(Branch.id.asc()).all()
    )
    branches = [branch for branch in branch_rows if bool(branch.active)]
    inactive_branches = {
        branch.id: branch for branch in branch_rows if not bool(branch.active)
    }
    points = point_model.query.filter_by(
        company_id=company_id, connection_id=connection_id, active=True
    ).order_by(point_model.pos_number.asc()).all()

    # Keep legacy assignments visible for diagnosis, but never count an
    # inactive branch as satisfying an active branch's readiness requirement.
    inactive_branch_assignments = []
    for branch_id, branch in inactive_branches.items():
        assigned_points = [
            point for point in points if point.branch_id == branch_id
        ]
        if assigned_points:
            inactive_branch_assignments.append({
                "branch_id": branch_id,
                "branch_name": branch.name,
                "point_numbers": [int(point.pos_number) for point in assigned_points],
            })

    assignments = []
    missing_branch_ids = []
    ambiguous_branch_ids = []
    if branches:
        for branch in branches:
            matches = [point for point in points if point.branch_id == branch.id]
            assignments.append({
                "branch_id": branch.id,
                "branch_name": branch.name,
                "point_numbers": [int(point.pos_number) for point in matches],
                "ready": len(matches) == 1,
            })
            if not matches:
                missing_branch_ids.append(branch.id)
            elif len(matches) > 1:
                ambiguous_branch_ids.append(branch.id)
        ready = not missing_branch_ids and not ambiguous_branch_ids
    else:
        unassigned = [point for point in points if point.branch_id is None]
        assignments = [{
            "branch_id": None,
            "branch_name": "Empresa sin sucursales",
            "point_numbers": [int(point.pos_number) for point in unassigned],
            "ready": len(unassigned) == 1,
        }]
        if not unassigned:
            missing_branch_ids.append(None)
        elif len(unassigned) > 1:
            ambiguous_branch_ids.append(None)
        ready = len(unassigned) == 1

    return {
        "ready": ready,
        "branch_count": len(branches),
        "active_point_count": len(points),
        "missing_branch_ids": missing_branch_ids,
        "ambiguous_branch_ids": ambiguous_branch_ids,
        "assignments": assignments,
        "inactive_branch_assignments": inactive_branch_assignments,
    }


def configure_connection(db_session, *, company, user_id: int | None, mode: str, environment: str):
    """Create or update one independent profile without replacing other profiles."""
    from app import (
        Company, FiscalAuthTicket, FiscalConnection, FiscalCredential,
        FiscalDocument, FiscalPointOfSale, FiscalExportPointOfSale,
    )

    locked_company = db_session.query(Company).filter_by(id=company.id).with_for_update().first()
    if locked_company is None:
        raise FiscalTenantError("Empresa inexistente.")
    company = locked_company

    normalized_mode = (mode or "").strip().lower()
    normalized_environment = (environment or "").strip().lower()
    if normalized_mode not in {"own", "delegated"}:
        raise FiscalConfigurationError("El modo fiscal debe ser own o delegated.")
    if normalized_environment not in {"homologacion", "produccion"}:
        raise FiscalConfigurationError("El ambiente ARCA debe ser homologacion o produccion.")
    if normalized_environment == "produccion" and not _production_enabled():
        raise FiscalConfigurationError("La emisión fiscal en producción está bloqueada hasta completar y aprobar la homologación.")

    issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
    operator_cuit = None
    if normalized_mode == "delegated":
        raw_operator = os.environ.get("ARCA_OPERATOR_CUIT")
        if not raw_operator:
            raise FiscalConfigurationError("Falta configurar ARCA_OPERATOR_CUIT para habilitar el modo delegado.")
        operator_cuit = normalize_cuit(raw_operator)
        if operator_cuit == issuer_cuit:
            raise FiscalConfigurationError("La CUIT operadora debe ser distinta de la CUIT emisora.")

    connection = (
        FiscalConnection.query.filter_by(
            company_id=company.id,
            mode=normalized_mode,
            environment=normalized_environment,
        )
        .populate_existing()
        .with_for_update()
        .first()
    )
    if connection is None:
        selected_exists = FiscalConnection.query.filter_by(
            company_id=company.id, is_selected=True
        ).first() is not None
        connection = FiscalConnection(
            company_id=company.id,
            mode=normalized_mode,
            environment=normalized_environment,
            issuer_cuit=issuer_cuit,
            operator_cuit=operator_cuit,
            service_name="wsfe",
            status="pending_credentials" if normalized_mode == "own" else "pending_delegation",
            is_selected=not selected_exists,
            created_by_user_id=user_id,
        )
        db_session.add(connection)
        db_session.flush()
        return connection

    identity_changed = (
        connection.issuer_cuit != issuer_cuit
        or connection.operator_cuit != operator_cuit
    )
    if identity_changed:
        if connection.issuance_lock_key:
            raise FiscalConfigurationError("No se puede actualizar este perfil durante una emisión fiscal en curso.")
        pending_document = FiscalDocument.query.filter(
            FiscalDocument.company_id == company.id,
            FiscalDocument.connection_id == connection.id,
            FiscalDocument.status.in_({"pending", "unknown"}),
        ).first()
        if pending_document is not None:
            raise FiscalConfigurationError(
                "No se puede cambiar la identidad fiscal del perfil mientras tenga un comprobante pendiente o indeterminado. Primero conciliá el resultado con ARCA."
            )
        db_session.query(FiscalAuthTicket).filter_by(
            company_id=company.id, connection_id=connection.id
        ).delete(synchronize_session=False)
        db_session.query(FiscalCredential).filter_by(
            company_id=company.id, connection_id=connection.id
        ).delete(synchronize_session=False)
        FiscalPointOfSale.query.filter_by(
            company_id=company.id, connection_id=connection.id
        ).update({"active": False, "branch_id": None}, synchronize_session=False)
        FiscalExportPointOfSale.query.filter_by(
            company_id=company.id, connection_id=connection.id
        ).update({"active": False, "branch_id": None}, synchronize_session=False)
        connection.delegation_confirmed_at = None
        connection.issuance_lock_key = None
        connection.issuance_lock_acquired_at = None
        connection.status = "pending_credentials" if normalized_mode == "own" else "pending_delegation"
        connection.last_successful_test_at = None
        connection.last_successful_test_fingerprint = None

    connection.issuer_cuit = issuer_cuit
    connection.operator_cuit = operator_cuit
    connection.service_name = "wsfe"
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


def _operator_credentials_from_environment(operator_cuit: str, environment: str) -> dict:
    """Load the operator key pair bound to one ARCA environment from server secrets.

    Homologation and production certificates are separate ARCA credentials.
    Never fall back from production to a homologation certificate.
    The central private key is never copied into tenant tables or exposed via APIs.
    """
    import base64
    import binascii

    normalized_environment = (environment or "").strip().lower()
    suffix_by_environment = {
        "homologacion": "HOMOLOGACION",
        "produccion": "PRODUCCION",
    }
    suffix = suffix_by_environment.get(normalized_environment)
    if suffix is None:
        raise FiscalConfigurationError("Ambiente ARCA inválido para las credenciales del operador.")

    configured_cuit = normalize_cuit(os.environ.get("ARCA_OPERATOR_CUIT"))
    if configured_cuit != normalize_cuit(operator_cuit):
        raise FiscalCredentialError("La CUIT operadora central no coincide con la configurada para esta conexión.")

    certificate_name = f"ARCA_OPERATOR_CERTIFICATE_B64_{suffix}"
    private_key_name = f"ARCA_OPERATOR_PRIVATE_KEY_B64_{suffix}"
    certificate_b64 = (os.environ.get(certificate_name) or "").strip()
    private_key_b64 = (os.environ.get(private_key_name) or "").strip()
    if not certificate_b64 or not private_key_b64:
        raise FiscalCredentialError(
            f"La plataforma todavía no configuró {certificate_name} y {private_key_name} como secretos del servidor."
        )
    try:
        certificate_pem = base64.b64decode(certificate_b64, validate=True)
        private_key_pem = base64.b64decode(private_key_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FiscalCredentialError("Las credenciales centrales del operador no están codificadas en base64 válido.") from exc

    inspected = inspect_certificate(
        certificate_pem,
        private_key_pem,
        expected_cuit=configured_cuit,
    )
    return {
        "certificate_pem": inspected["certificate_pem"],
        "private_key_pem": inspected["private_key_pem"],
        "fingerprint": inspected["fingerprint"],
        "certificate_cuit": inspected["cuit"],
        "certificate_not_before": inspected["not_before"],
        "certificate_not_after": inspected["not_after"],
        "key_version": "render-secret",
    }


def operator_credential_summary(operator_cuit: str, environment: str) -> dict | None:
    """Return non-secret certificate metadata for the tenant status screen."""
    try:
        loaded = _operator_credentials_from_environment(operator_cuit, environment)
    except FiscalCredentialError:
        return None
    return {
        "fingerprint": loaded["fingerprint"],
        "certificate_cuit": loaded["certificate_cuit"],
        "not_before": loaded["certificate_not_before"].isoformat(),
        "not_after": loaded["certificate_not_after"].isoformat(),
        "source": "platform",
    }


def store_credentials(db_session, *, company_id: int, connection_id: int, certificate_pem: str, private_key_pem: str):
    from app import FiscalConnection, FiscalCredential

    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company_id).populate_existing().with_for_update().first()
    if connection is None:
        raise FiscalTenantError("La conexión fiscal no pertenece a esta empresa.")
    if connection.issuance_lock_key:
        raise FiscalConfigurationError("No se pueden reemplazar credenciales durante una emisión fiscal en curso.")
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
    if connection.mode != "own":
        raise FiscalConfigurationError(
            "Las credenciales del operador delegado se administran centralmente por StockArMobile; no se cargan desde la cuenta del comercio."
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
    connection.last_successful_test_at = None
    connection.last_successful_test_fingerprint = None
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
    # The operator certificate and private key are platform-owned Render
    # secrets. A tenant administrator must never upload or receive them.
    _operator_credentials_from_environment(connection.operator_cuit, connection.environment)
    connection.delegation_confirmed_at = datetime.utcnow()
    connection.status = "ready"
    connection.last_successful_test_at = None
    connection.last_successful_test_fingerprint = None
    db_session.flush()
    return connection


def resolve_connection(*, company_id: int, connection_id: int | None = None, require_ready: bool = True):
    """Resolve a tenant-owned fiscal profile, defaulting to its selected profile."""
    from app import Company, FiscalConnection, FiscalCredential

    company = Company.query.filter_by(id=company_id).first()
    if company is None:
        raise FiscalTenantError("Empresa inexistente.")

    if connection_id is not None:
        connection = FiscalConnection.query.filter_by(
            id=int(connection_id), company_id=company.id
        ).first()
        if connection is None:
            raise FiscalTenantError("El perfil fiscal indicado no pertenece a esta empresa.")
    else:
        connection = FiscalConnection.query.filter_by(
            company_id=company.id, is_selected=True
        ).first()
        if connection is None:
            profiles = FiscalConnection.query.filter_by(company_id=company.id).order_by(FiscalConnection.id.asc()).all()
            if len(profiles) == 1:
                connection = profiles[0]
            elif len(profiles) > 1:
                raise FiscalConfigurationError("Hay varios perfiles ARCA configurados, pero ninguno está seleccionado para emitir.")
            else:
                raise FiscalConfigurationError("La empresa todavía no configuró una conexión ARCA.")

    if require_ready and connection.environment == "produccion":
        if not _production_enabled():
            raise FiscalConfigurationError("La emisión fiscal en producción está bloqueada por la protección global.")
        if not bool(getattr(company, "fiscal_production_enabled", False)):
            raise FiscalConfigurationError("La emisión fiscal en producción no está habilitada para esta empresa por SuperAdmin.")
    issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
    if issuer_cuit != connection.issuer_cuit:
        raise FiscalConfigurationError("La CUIT fiscal de la empresa cambió. Revisá este perfil antes de usarlo.")
    if connection.mode == "delegated" and not connection.delegation_confirmed_at:
        raise FiscalConfigurationError("La delegación formal todavía no fue confirmada para este perfil.")
    if require_ready and connection.status != "ready":
        raise FiscalConfigurationError("El perfil ARCA todavía no está listo.")
    if require_ready:
        if connection.mode == "delegated":
            _operator_credentials_from_environment(connection.operator_cuit, connection.environment)
        elif not FiscalCredential.query.filter_by(
            company_id=company.id, connection_id=connection.id
        ).first():
            raise FiscalConfigurationError("El perfil ARCA propio no tiene credenciales cargadas.")
    return company, connection


def get_production_authorization_status(*, company_id: int) -> dict:
    """Fail-closed production readiness, scoped to the selected production profile.

    A cached WSAA ticket counts only when it was minted with the currently
    configured certificate. Domestic POS readiness is evaluated per active
    branch; export readiness is reported separately and never substitutes a
    WSFEv1 point or ticket.
    """
    from app import Company, FiscalConnection, FiscalCredential, FiscalDocument, FiscalAuthTicket

    company = Company.query.filter_by(id=company_id).first()
    if company is None:
        raise FiscalTenantError("Empresa inexistente.")
    connection = FiscalConnection.query.filter_by(
        company_id=company_id, environment="produccion", is_selected=True
    ).first()
    requirements = {
        "global_protection": _production_enabled(),
        "company_authorized": bool(getattr(company, "fiscal_production_enabled", False)),
        "profile_complete": bool(normalize_cuit(getattr(company, "tax_id", None))),
        "production_profile_selected": connection is not None,
        "connection_ready": False,
        "connection_configured": connection is not None,
        "certificate_valid": False,
        "issuer_cuit_valid": False,
        "production_point_of_sale": False,
        "delegation_confirmed": False,
        "wsaa_ticket_valid": False,
        "wsfev1_test_passed": False,
        "no_pending_attempts": True,
    }
    certificate_summary = None
    point_readiness = {
        "ready": False, "branch_count": 0, "active_point_count": 0,
        "missing_branch_ids": [], "ambiguous_branch_ids": [], "assignments": [],
    }
    export_readiness = {
        "wsfex_ticket_valid": False,
        "export_point_of_sale_ready": False,
        "ready": False,
        "point_of_sale": {
            "ready": False, "branch_count": 0, "active_point_count": 0,
            "missing_branch_ids": [], "ambiguous_branch_ids": [], "assignments": [],
        },
    }

    if connection is not None:
        issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
        requirements["issuer_cuit_valid"] = bool(issuer_cuit) and issuer_cuit == connection.issuer_cuit
        requirements["connection_ready"] = connection.status == "ready"
        requirements["delegation_confirmed"] = (
            connection.mode != "delegated" or bool(connection.delegation_confirmed_at)
        )
        pending = FiscalDocument.query.filter(
            FiscalDocument.company_id == company_id,
            FiscalDocument.connection_id == connection.id,
            FiscalDocument.status.in_({"pending", "unknown"}),
        ).first()
        requirements["no_pending_attempts"] = pending is None

        point_readiness = get_point_of_sale_readiness(
            company_id=company_id, connection_id=connection.id
        )
        requirements["production_point_of_sale"] = bool(point_readiness["ready"])

        expected_cuit = (
            normalize_cuit(connection.operator_cuit)
            if connection.mode == "delegated" and connection.operator_cuit
            else issuer_cuit
        )
        if connection.mode == "delegated":
            certificate_summary = (
                operator_credential_summary(connection.operator_cuit, "produccion")
                if connection.operator_cuit else None
            )
            if certificate_summary:
                not_before = datetime.fromisoformat(certificate_summary["not_before"])
                not_after = datetime.fromisoformat(certificate_summary["not_after"])
                now = _utcnow_naive()
                requirements["certificate_valid"] = bool(
                    normalize_cuit(certificate_summary.get("certificate_cuit")) == expected_cuit
                    and not_before <= now <= not_after
                )
        elif connection.mode == "own":
            credential = FiscalCredential.query.filter_by(
                company_id=company_id, connection_id=connection.id
            ).first()
            if credential is not None:
                now = _utcnow_naive()
                requirements["certificate_valid"] = bool(
                    credential.certificate_not_before and credential.certificate_not_after
                    and credential.certificate_not_before <= now <= credential.certificate_not_after
                    and normalize_cuit(credential.certificate_cuit) == expected_cuit
                )
                certificate_summary = {
                    "fingerprint": credential.certificate_fingerprint,
                    "certificate_cuit": credential.certificate_cuit,
                    "not_before": credential.certificate_not_before.isoformat() if credential.certificate_not_before else None,
                    "not_after": credential.certificate_not_after.isoformat() if credential.certificate_not_after else None,
                    "source": "company",
                }

        current_fingerprint = certificate_summary.get("fingerprint") if certificate_summary else None
        now = _utcnow_naive()
        wsaa_ticket = FiscalAuthTicket.query.filter_by(
            company_id=company_id, connection_id=connection.id,
            environment="produccion", service_name=connection.service_name or "wsfe",
        ).filter(FiscalAuthTicket.expires_at > now).first()
        requirements["wsaa_ticket_valid"] = bool(
            requirements["certificate_valid"]
            and wsaa_ticket is not None
            and current_fingerprint
            and wsaa_ticket.certificate_fingerprint == current_fingerprint
        )
        requirements["wsfev1_test_passed"] = bool(
            requirements["certificate_valid"]
            and connection.last_successful_test_at is not None
            and current_fingerprint
            and connection.last_successful_test_fingerprint == current_fingerprint
        )

        wsfex_ticket = FiscalAuthTicket.query.filter_by(
            company_id=company_id, connection_id=connection.id,
            environment="produccion", service_name="wsfex",
        ).filter(FiscalAuthTicket.expires_at > now).first()
        export_point_readiness = get_point_of_sale_readiness(
            company_id=company_id, connection_id=connection.id, export=True
        )
        export_ticket_valid = bool(
            requirements["certificate_valid"]
            and wsfex_ticket is not None
            and current_fingerprint
            and wsfex_ticket.certificate_fingerprint == current_fingerprint
        )
        export_readiness = {
            "wsfex_ticket_valid": export_ticket_valid,
            "export_point_of_sale_ready": bool(export_point_readiness["ready"]),
            "configuration_ready": bool(export_ticket_valid and export_point_readiness["ready"]),
            "wsfex_test_passed": False,
            "ready": False,
            "point_of_sale": export_point_readiness,
        }

    return {
        "company_id": company.id,
        "company_name": company.name,
        "enabled": bool(getattr(company, "fiscal_production_enabled", False)),
        "enabled_at": getattr(company, "fiscal_production_enabled_at", None),
        "enabled_by_user_id": getattr(company, "fiscal_production_enabled_by_user_id", None),
        "reason": getattr(company, "fiscal_production_reason", None),
        "environment": connection.environment if connection is not None else None,
        "mode": connection.mode if connection is not None else None,
        "requirements": requirements,
        "certificate": certificate_summary,
        "point_of_sale_readiness": point_readiness,
        "export_readiness": export_readiness,
    }

def set_production_authorization(db_session, *, company_id: int, authorized_by_user_id: int, enabled: bool, reason: str):
    from app import Company, FiscalProductionAuthorization, User, record_audit

    superadmin = User.query.filter_by(id=authorized_by_user_id).first()
    if superadmin is None or superadmin.role != "superadmin":
        raise FiscalTenantError("Solo un usuario SuperAdmin puede cambiar la habilitación fiscal productiva.")
    company = Company.query.filter_by(id=company_id).with_for_update().first()
    if company is None:
        raise FiscalTenantError("Empresa inexistente.")
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 5:
        raise FiscalConfigurationError("El motivo debe tener al menos 5 caracteres.")

    previous_status = bool(getattr(company, "fiscal_production_enabled", False))
    desired_status = bool(enabled)
    if desired_status:
        status = get_production_authorization_status(company_id=company_id)
        if not status["requirements"]["global_protection"]:
            raise FiscalConfigurationError(
                "La protección global de producción está desactivada. No se puede habilitar una empresa mientras exista ese bloqueo."
            )
        blocking = [
            name for name, value in status["requirements"].items()
            if name not in {"global_protection", "company_authorized"} and not value
        ]
        if blocking:
            raise FiscalConfigurationError("No se puede habilitar producción: requisitos pendientes: " + ", ".join(blocking))

    now = _utcnow_naive()
    company.fiscal_production_enabled = desired_status
    company.fiscal_production_updated_at = now
    if desired_status:
        company.fiscal_production_enabled_at = now
        company.fiscal_production_enabled_by_user_id = authorized_by_user_id
        company.fiscal_production_reason = clean_reason
    else:
        company.fiscal_production_enabled_at = None
        company.fiscal_production_enabled_by_user_id = authorized_by_user_id
        company.fiscal_production_reason = clean_reason

    db_session.add(FiscalProductionAuthorization(
        company_id=company.id,
        enabled=desired_status,
        previous_status=previous_status,
        authorized_by_user_id=authorized_by_user_id,
        reason=clean_reason,
        created_at=now,
    ))
    record_audit(
        action="fiscal_production_authorization_changed",
        entity="company",
        entity_id=company.id,
        detail=f"enabled={desired_status}; previous={previous_status}; reason={clean_reason}",
        user_id=authorized_by_user_id,
        company_id=company.id,
    )
    db_session.flush()
    return get_production_authorization_status(company_id=company.id)


def select_connection(db_session, *, company_id: int, connection_id: int):
    """Select a tested fiscal profile. Production may be selected before its
    company authorization, but only after a successful read-only WSFEv1 test.
    Invoice issuance remains blocked by resolve_connection(require_ready=True).
    """
    from app import Company, FiscalConnection, FiscalDocument, FiscalAuthTicket

    locked_company = (
        db_session.query(Company)
        .filter_by(id=company_id)
        .with_for_update()
        .first()
    )
    if locked_company is None:
        raise FiscalTenantError("Empresa inexistente.")

    company, target = resolve_connection(
        company_id=company_id, connection_id=connection_id, require_ready=False
    )
    preauthorization_probe = (
        target.environment == "produccion"
        and not bool(getattr(company, "fiscal_production_enabled", False))
    )
    if target.environment == "produccion":
        if target.status != "ready":
            raise FiscalConfigurationError("El perfil ARCA todavía no está listo.")
        if not preauthorization_probe:
            resolve_connection(
                company_id=company_id, connection_id=connection_id, require_ready=True
            )
        credentials = load_credentials(
            company_id=company_id,
            connection_id=connection_id,
            allow_pre_authorization_probe=preauthorization_probe,
        )
        if (
            not target.last_successful_test_at
            or not target.last_successful_test_fingerprint
            or target.last_successful_test_fingerprint != credentials.get("fingerprint")
        ):
            raise FiscalConfigurationError(
                "Antes de seleccionar producción, ejecutá y aprobá la prueba WSAA/WSFEv1 con el certificado vigente."
            )
    else:
        resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )

    profiles = (
        FiscalConnection.query.filter_by(company_id=company.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    if any(profile.issuance_lock_key for profile in profiles):
        raise FiscalConfigurationError(
            "No se puede cambiar el perfil activo mientras haya una emisión fiscal en curso."
        )
    unresolved = FiscalDocument.query.filter(
        FiscalDocument.issuer_cuit == target.issuer_cuit,
        FiscalDocument.environment == target.environment,
        FiscalDocument.status.in_({"pending", "unknown"}),
    ).first()
    if unresolved is not None:
        raise FiscalConfigurationError(
            "No se puede cambiar el perfil activo mientras exista un comprobante pendiente o indeterminado para esta CUIT y ambiente. Primero conciliá ese intento con ARCA."
        )

    active_ticket = FiscalAuthTicket.query.filter_by(
        company_id=company.id,
        connection_id=target.id,
        environment=target.environment,
        service_name=target.service_name,
    ).filter(FiscalAuthTicket.expires_at > _utcnow_naive()).first()
    if active_ticket is None:
        raise FiscalConfigurationError(
            "Antes de seleccionar este perfil, probá su conexión WSAA/WSFEv1 y verificá que ARCA devuelva un ticket vigente."
        )

    # Clear the prior partial-unique-index entry before setting the new row.
    for profile in profiles:
        if profile.is_selected and profile.id != target.id:
            profile.is_selected = False
    db_session.flush()
    target.is_selected = True
    db_session.flush()
    return target


def load_credentials(*, company_id: int, connection_id: int, allow_pre_authorization_probe: bool = False):
    from app import Company, FiscalConnection, FiscalCredential

    company = Company.query.filter_by(id=company_id).first()
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company_id).first()
    if connection is None:
        raise FiscalTenantError("La conexión fiscal no pertenece a esta empresa.")
    if connection.environment == "produccion":
        if not _production_enabled():
            raise FiscalCredentialError("La protección global de producción fiscal está desactivada.")
        if company is None:
            raise FiscalCredentialError("Empresa inexistente para el perfil fiscal.")
        if not bool(getattr(company, "fiscal_production_enabled", False)) and not allow_pre_authorization_probe:
            raise FiscalCredentialError("La emisión fiscal productiva no está habilitada para esta empresa.")
    if connection.mode == "delegated":
        # Central operator material is fetched only into process memory from
        # Render secrets. No per-company duplicate of the operator private key.
        return _operator_credentials_from_environment(connection.operator_cuit, connection.environment)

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


def get_or_refresh_ticket(
    db_session, *, company_id: int, connection, credentials: dict,
    wsaa_client, service_name: str | None = None,
    allow_pre_authorization_probe: bool = False,
):
    """Return a cached WSAA ticket for one ARCA service without mutating the connection.

    One certificate/connection can have independent WSFE and WSFEX tickets.
    The connection's configured primary service remains untouched; each ticket
    is stored under its own (connection, environment, service_name) key.
    """
    from app import Company, FiscalAuthTicket, FiscalConnection, FiscalCredential

    company = Company.query.filter_by(id=company_id).first()
    if connection.environment == "produccion":
        if not _production_enabled():
            raise FiscalConfigurationError("La protección global de producción fiscal está desactivada.")
        if company is None:
            raise FiscalConfigurationError("Empresa inexistente para el perfil fiscal.")
        if not bool(getattr(company, "fiscal_production_enabled", False)) and not allow_pre_authorization_probe:
            raise FiscalConfigurationError("La emisión fiscal productiva no está habilitada para esta empresa.")

    selected_service = str(service_name or connection.service_name or "").strip().lower()
    if selected_service not in {"wsfe", "wsfex"}:
        raise FiscalConfigurationError("El servicio WSAA solicitado no está habilitado en StockArMobile.")
    identity = (
        connection.mode, connection.environment, connection.issuer_cuit,
        connection.operator_cuit, connection.service_name,
    )
    connection = (
        FiscalConnection.query.filter_by(id=connection.id, company_id=company_id)
        .populate_existing().with_for_update().first()
    )
    if connection is None:
        raise FiscalTenantError("La conexión fiscal no pertenece a esta empresa.")
    if identity != (
        connection.mode, connection.environment, connection.issuer_cuit,
        connection.operator_cuit, connection.service_name,
    ):
        raise FiscalConfigurationError("La conexión fiscal cambió antes de renovar el ticket WSAA.")
    if connection.mode == "own" and credentials.get("fingerprint"):
        stored = FiscalCredential.query.filter_by(
            company_id=company_id, connection_id=connection.id
        ).first()
        if stored is None or stored.certificate_fingerprint != credentials["fingerprint"]:
            raise FiscalCredentialError("Las credenciales cambiaron antes de renovar el ticket WSAA.")

    now = _utcnow_naive()
    ticket = FiscalAuthTicket.query.filter_by(
        company_id=company_id,
        connection_id=connection.id,
        environment=connection.environment,
        service_name=selected_service,
    ).with_for_update().first()
    current_fingerprint = credentials.get("fingerprint")
    if (
        ticket
        and ticket.expires_at > now + timedelta(minutes=5)
        and ticket.certificate_fingerprint == current_fingerprint
    ):
        return {
            "token": decrypt_secret(ticket.encrypted_token, ticket.key_version).decode("utf-8"),
            "sign": decrypt_secret(ticket.encrypted_sign, ticket.key_version).decode("utf-8"),
            "expires_at": ticket.expires_at,
        }

    fresh = wsaa_client.login(
        certificate_pem=credentials["certificate_pem"],
        private_key_pem=credentials["private_key_pem"],
        environment=connection.environment,
        service=selected_service,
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
            service_name=selected_service,
            encrypted_token=token_cipher,
            encrypted_sign=sign_cipher,
            key_version=version_a,
            expires_at=fresh["expires_at"],
            certificate_fingerprint=current_fingerprint,
        )
        db_session.add(ticket)
    else:
        ticket.encrypted_token = token_cipher
        ticket.encrypted_sign = sign_cipher
        ticket.key_version = version_a
        ticket.expires_at = fresh["expires_at"]
        ticket.certificate_fingerprint = current_fingerprint
        ticket.created_at = now
    db_session.flush()
    return fresh
