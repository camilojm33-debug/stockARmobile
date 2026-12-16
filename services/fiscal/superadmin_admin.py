"""Central ARCA administration for Super Admin.

All write operations are scoped to an explicit company_id and reuse the existing
tenant fiscal services. This module never impersonates a tenant.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user

from stockarmobile.decorators import superadmin_required

bp = Blueprint("fiscal_admin", __name__, url_prefix="/superadmin/fiscal")

IVA_CONDITIONS = {
    "1": "Responsable Inscripto",
    "4": "Sujeto Exento",
    "6": "Monotributo",
    "13": "Monotributista Social",
    "16": "Monotributista Trabajador Independiente",
}


def _company_or_404(company_id):
    from app import Company
    return Company.query.filter_by(id=int(company_id)).first_or_404()


def _step_up():
    # Reuse the established Super Admin 10-minute reauthentication policy.
    from saas import _require_superadmin_step_up
    return _require_superadmin_step_up()


def _audit(company, action, detail):
    from app import record_audit
    record_audit(
        action=action,
        entity="company",
        entity_id=company.id,
        company_id=company.id,
        user_id=current_user.id,
        detail=json.dumps(detail, ensure_ascii=False, default=str)[:12000],
        ip_address=request.remote_addr,
    )


def _profile_cards(company_id):
    from app import FiscalConnection, FiscalCredential, FiscalPointOfSale
    from services.fiscal.connection_service import operator_credential_summary

    connections = (
        FiscalConnection.query.filter_by(company_id=company_id)
        .order_by(
            FiscalConnection.is_selected.desc(),
            FiscalConnection.environment.asc(),
            FiscalConnection.mode.asc(),
        )
        .all()
    )
    cards = []
    for connection in connections:
        credential = FiscalCredential.query.filter_by(
            company_id=company_id, connection_id=connection.id
        ).first()
        summary = None
        if connection.mode == "delegated":
            summary = operator_credential_summary(
                connection.operator_cuit, connection.environment
            )
        elif credential is not None:
            summary = {
                "certificate_cuit": credential.certificate_cuit,
                "not_after": credential.certificate_not_after.isoformat()
                if credential.certificate_not_after else None,
                "source": "company",
            }
        points = (
            FiscalPointOfSale.query.filter_by(
                company_id=company_id, connection_id=connection.id
            )
            .order_by(FiscalPointOfSale.pos_number.asc())
            .all()
        )
        expired = False
        if summary and summary.get("not_after"):
            expiry = datetime.fromisoformat(summary["not_after"]).replace(tzinfo=None)
            expired = expiry <= datetime.now(timezone.utc).replace(tzinfo=None)
        cards.append({
            "connection": connection,
            "credential": summary,
            "credential_expired": expired,
            "points": points,
        })
    return cards


def _render_panel(company_id=None, form_values=None):
    from app import Branch, Company, FiscalConnection, db
    from services.business_billing_service import BusinessBillingService

    q = (request.args.get("q") or "").strip()[:120]
    page = max(1, request.args.get("page", default=1, type=int) or 1)
    query = Company.query
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(
            Company.name.ilike(like),
            Company.legal_name.ilike(like),
            Company.tax_id.ilike(like),
        ))
    pagination = query.order_by(Company.name.asc()).paginate(
        page=page, per_page=25, error_out=False
    )
    rows = []
    for company in pagination.items:
        config = BusinessBillingService.load_config(company)
        fiscal = config.get("fiscal") or {}
        missing = []
        if not (company.tax_id or "").strip():
            missing.append("CUIT")
        if not (company.legal_name or "").strip():
            missing.append("Razón social")
        if not str(fiscal.get("iva_condition_id") or "").strip():
            missing.append("Condición IVA")
        if not (fiscal.get("fiscal_address") or company.address or "").strip():
            missing.append("Domicilio fiscal")
        rows.append({
            "company": company,
            "missing": missing,
            "complete": not missing,
            "profile_count": FiscalConnection.query.filter_by(
                company_id=company.id
            ).count(),
        })

    selected_company = None
    billing_config = None
    profile_cards = []
    branches = []
    production_status = None
    if company_id is not None:
        selected_company = _company_or_404(company_id)
        billing_config = BusinessBillingService.load_config(selected_company)
        profile_cards = _profile_cards(selected_company.id)
        from services.fiscal.connection_service import get_production_authorization_status
        production_status = get_production_authorization_status(company_id=selected_company.id)
        branches = (
            Branch.query.filter_by(company_id=selected_company.id)
            .order_by(Branch.name.asc())
            .all()
        )
    return render_template(
        "saas/fiscal_companies.html",
        rows=rows,
        pagination=pagination,
        filters={"q": q},
        selected_company=selected_company,
        billing_config=billing_config,
        production_status=production_status,
        profile_cards=profile_cards,
        branches=branches,
        iva_conditions=IVA_CONDITIONS,
        document_types=BusinessBillingService.DOCUMENT_TYPES,
        form_values=form_values,
    )


@bp.get("/empresas")
@superadmin_required
def companies():
    return _render_panel()


@bp.get("/empresas/<int:company_id>")
@superadmin_required
def company_detail(company_id):
    return _render_panel(company_id)


@bp.post("/empresas/<int:company_id>/produccion")
@superadmin_required
def set_production_authorization(company_id):
    from app import db
    from services.fiscal.connection_service import set_production_authorization
    from services.fiscal.exceptions import FiscalError

    company = _company_or_404(company_id)
    if not _step_up():
        flash("Esta acción requiere reautenticación reciente del SuperAdmin.", "warning")
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))

    enabled_raw = str(request.form.get("enabled") or "").strip().lower()
    enabled = enabled_raw in {"1", "true", "yes", "on"}
    reason = str(request.form.get("reason") or "").strip()
    try:
        set_production_authorization(
            db.session,
            company_id=company.id,
            authorized_by_user_id=current_user.id,
            enabled=enabled,
            reason=reason,
        )
        db.session.commit()
    except FiscalError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    flash("Habilitación fiscal productiva actualizada.", "success")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/datos")
@superadmin_required
def save_company(company_id):
    from app import FiscalConnection, db
    from services.business_billing_service import BusinessBillingService
    from services.fiscal.certificates import normalize_cuit
    from services.fiscal.connection_service import configure_connection
    from services.fiscal.exceptions import FiscalError

    company = _company_or_404(company_id)
    # Keep the submitted fiscal form in the response when step-up is missing,
    # invalid, locked, or a later validation fails. Never echo secrets or CSRF.
    form_values = {
        key: value
        for key, value in request.form.items()
        if key not in {"step_up_password", "csrf_token"}
    }
    if not _step_up():
        return _render_panel(company.id, form_values=form_values)
    reason = (request.form.get("reason") or "").strip()[:500]
    if len(reason) < 5:
        flash("Indicá el motivo del cambio (mínimo 5 caracteres).", "warning")
        return _render_panel(company.id, form_values=form_values)

    try:
        config = BusinessBillingService.load_config(company)
        fiscal = dict(config.get("fiscal") or {})
        old = {
            "trade_name": company.name,
            "tax_id": company.tax_id or "",
            "legal_name": company.legal_name or "",
            "fiscal_address": fiscal.get("fiscal_address") or company.address or "",
            "province": company.province or "",
            "city": company.city or "",
            "postal_code": company.postal_code or "",
            "iva_condition_id": str(fiscal.get("iva_condition_id") or ""),
            "activity_start": fiscal.get("activity_start") or "",
            "gross_income": fiscal.get("gross_income") or "",
            "jurisdiction": fiscal.get("jurisdiction") or "",
            "branch_name": fiscal.get("branch_name") or "Casa central",
            "additional_data": fiscal.get("additional_data") or "",
            "documents_enabled": dict(config.get("documents_enabled") or {}),
        }
        raw_cuit = (request.form.get("tax_id") or "").strip()
        normalized_cuit = normalize_cuit(raw_cuit) if raw_cuit else ""
        iva_code = (request.form.get("iva_condition_id") or "").strip()
        if iva_code and iva_code not in IVA_CONDITIONS:
            raise ValueError("La condición frente al IVA no corresponde a un código admitido por ARCA.")
        activity_start = (request.form.get("activity_start") or "").strip()
        if activity_start:
            datetime.strptime(activity_start, "%Y-%m-%d")
        trade_name = (request.form.get("trade_name") or "").strip()[:160]
        if not trade_name:
            raise ValueError("El nombre comercial es obligatorio.")

        profiles = FiscalConnection.query.filter_by(
            company_id=company.id
        ).order_by(FiscalConnection.id.asc()).all()
        if profiles and not normalized_cuit:
            raise ValueError("No se puede quitar el CUIT mientras existan perfiles ARCA configurados.")

        new = {
            "trade_name": trade_name,
            "tax_id": normalized_cuit,
            "legal_name": (request.form.get("legal_name") or "").strip()[:160],
            "fiscal_address": (request.form.get("fiscal_address") or "").strip()[:255],
            "province": (request.form.get("province") or "").strip()[:120],
            "city": (request.form.get("city") or "").strip()[:120],
            "postal_code": (request.form.get("postal_code") or "").strip()[:20],
            "iva_condition_id": iva_code,
            "activity_start": activity_start,
            "gross_income": (request.form.get("gross_income") or "").strip()[:80],
            "jurisdiction": (request.form.get("jurisdiction") or "").strip()[:120],
            "branch_name": (request.form.get("branch_name") or "").strip()[:80] or "Casa central",
            "additional_data": (request.form.get("additional_data") or "").strip()[:2000],
            "documents_enabled": {
                key: bool(request.form.get("doc_" + key))
                for key, _label in BusinessBillingService.DOCUMENT_TYPES
            },
        }
        company.name = new["trade_name"]
        company.tax_id = new["tax_id"] or None
        company.legal_name = new["legal_name"] or None
        company.address = new["fiscal_address"] or None
        company.province = new["province"] or None
        company.city = new["city"] or None
        company.postal_code = new["postal_code"] or None
        fiscal.update({
            "tax_id": new["tax_id"],
            "legal_name": new["legal_name"],
            "fiscal_address": new["fiscal_address"],
            "iva_condition_id": int(iva_code) if iva_code else None,
            "iva_condition": IVA_CONDITIONS.get(iva_code, ""),
            "tax_profile": IVA_CONDITIONS.get(iva_code, ""),
            "activity_start": new["activity_start"],
            "gross_income": new["gross_income"],
            "jurisdiction": new["jurisdiction"],
            "branch_name": new["branch_name"],
            "province": new["province"],
            "city": new["city"],
            "postal_code": new["postal_code"],
            "additional_data": new["additional_data"],
        })
        config["fiscal"] = fiscal
        config["documents_enabled"] = new["documents_enabled"]
        BusinessBillingService.save_config(company, config)

        # CUIT changes go through the existing fiscal lifecycle service.
        # It invalidates credentials/tickets and rejects unresolved attempts.
        if old["tax_id"] != new["tax_id"]:
            for profile in profiles:
                configure_connection(
                    db.session, company=company, user_id=current_user.id,
                    mode=profile.mode, environment=profile.environment,
                )

        changes = {
            key: {"old": old.get(key), "new": new.get(key)}
            for key in new if old.get(key) != new.get(key)
        }
        _audit(company, "superadmin_fiscal_profile_updated", {
            "changes": changes,
            "reason": reason,
            "note": "Cambios internos de StockArMobile; no modifican por sí solos los registros oficiales de ARCA.",
        })
        db.session.commit()
        flash("Datos fiscales de la empresa actualizados.", "success")
    except (FiscalError, ValueError, TypeError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return _render_panel(company.id, form_values=form_values)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudieron guardar datos fiscales company_id=%s", company.id)
        flash("No se pudieron guardar los datos fiscales. No se aplicaron cambios.", "danger")
        return _render_panel(company.id, form_values=form_values)
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles")
@superadmin_required
def create_connection(company_id):
    from app import db
    from services.fiscal.connection_service import configure_connection
    from services.fiscal.exceptions import FiscalError

    company = _company_or_404(company_id)
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    try:
        if not (company.tax_id or "").strip():
            raise ValueError("Primero completá y validá el CUIT emisor.")
        connection = configure_connection(
            db.session, company=company, user_id=current_user.id,
            mode=(request.form.get("mode") or "").strip().lower(),
            environment=(request.form.get("environment") or "homologacion").strip().lower(),
        )
        _audit(company, "superadmin_fiscal_connection_created", {
            "connection_id": connection.id,
            "mode": connection.mode,
            "environment": connection.environment,
            "issuer_cuit": connection.issuer_cuit,
        })
        db.session.commit()
        flash("Perfil guardado. Completá las credenciales o la delegación y luego probá la conexión.", "success")
    except (FiscalError, ValueError, TypeError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo configurar perfil ARCA company_id=%s", company.id)
        flash("No se pudo guardar el perfil ARCA.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles/<int:connection_id>/credenciales")
@superadmin_required
def upload_credentials(company_id, connection_id):
    from app import FiscalConnection, db
    from services.fiscal.connection_service import store_credentials
    from services.fiscal.exceptions import FiscalError

    company = _company_or_404(company_id)
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company.id).first_or_404()
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    try:
        cert_file = request.files.get("certificate_file")
        key_file = request.files.get("private_key_file")
        if cert_file is None or key_file is None:
            raise ValueError("Seleccioná el certificado y la clave privada.")
        cert_bytes, key_bytes = cert_file.read(128 * 1024 + 1), key_file.read(128 * 1024 + 1)
        if len(cert_bytes) > 128 * 1024 or len(key_bytes) > 128 * 1024:
            raise ValueError("Cada archivo puede pesar como máximo 128 KiB.")
        stored_credential = store_credentials(
            db.session, company_id=company.id, connection_id=connection.id,
            certificate_pem=cert_bytes.decode("utf-8"),
            private_key_pem=key_bytes.decode("utf-8"),
        )
        _audit(company, "superadmin_fiscal_credentials_updated", {
            "connection_id": connection.id,
            "certificate_metadata": {
                "fingerprint": stored_credential.certificate_fingerprint,
                "subject": (stored_credential.certificate_subject or "")[:500],
                "certificate_cuit": stored_credential.certificate_cuit,
                "serial": stored_credential.certificate_serial,
                "not_before": (
                    stored_credential.certificate_not_before.isoformat()
                    if stored_credential.certificate_not_before else None
                ),
                "not_after": (
                    stored_credential.certificate_not_after.isoformat()
                    if stored_credential.certificate_not_after else None
                ),
            },
            "note": "Metadatos públicos del certificado registrados. PEM, clave privada y material secreto omitidos.",
        })
        db.session.commit()
        flash("Certificado validado y almacenado cifrado. Ahora podés probar la conexión.", "success")
    except (FiscalError, ValueError, TypeError, UnicodeDecodeError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo cargar certificado company_id=%s connection_id=%s", company.id, connection.id)
        flash("No se pudieron guardar las credenciales.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles/<int:connection_id>/delegacion")
@superadmin_required
def confirm_delegation(company_id, connection_id):
    from app import FiscalConnection, db
    from services.fiscal.connection_service import confirm_delegation as record_delegation
    from services.fiscal.exceptions import FiscalError

    company = _company_or_404(company_id)
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company.id).first_or_404()
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    try:
        if request.form.get("formal_delegation_done") != "1":
            raise ValueError("Confirmá que la delegación ya fue realizada y aceptada formalmente en ARCA.")
        record_delegation(db.session, company_id=company.id, connection_id=connection.id)
        _audit(company, "superadmin_fiscal_delegation_recorded", {
            "connection_id": connection.id,
            "issuer_cuit": connection.issuer_cuit,
            "operator_cuit": connection.operator_cuit,
            "note": "Declaración administrativa; la aplicación no consulta automáticamente el Administrador de Relaciones de ARCA.",
        })
        db.session.commit()
        flash("Declaración administrativa registrada. La delegación formal debe existir y estar aceptada en ARCA.", "success")
    except (FiscalError, ValueError, TypeError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo registrar delegación company_id=%s connection_id=%s", company.id, connection.id)
        flash("No se pudo registrar la delegación.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles/<int:connection_id>/probar")
@superadmin_required
def test_connection(company_id, connection_id):
    from app import FiscalConnection, db
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationError, FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfev1_client import WSFEv1Client

    company = _company_or_404(company_id)
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company.id).first_or_404()
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    try:
        preauthorization_probe = (
            connection.environment == "produccion"
            and not bool(getattr(company, "fiscal_production_enabled", False))
        )
        _, connection = resolve_connection(
            company_id=company.id,
            connection_id=connection.id,
            require_ready=not preauthorization_probe,
        )
        if connection.status != "ready":
            from services.fiscal.exceptions import FiscalConfigurationError
            raise FiscalConfigurationError("El perfil ARCA todavía no está listo.")
        credentials = load_credentials(
            company_id=company.id,
            connection_id=connection.id,
            allow_pre_authorization_probe=preauthorization_probe,
        )
        ticket = get_or_refresh_ticket(
            db.session, company_id=company.id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(),
            allow_pre_authorization_probe=preauthorization_probe,
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        client = WSFEv1Client(environment=connection.environment)
        client.available_invoice_types(auth=auth)
        warning = None
        try:
            client.available_points(auth=auth)
        except FiscalAuthorizationError as exc:
            if connection.environment != "homologacion" or not client.is_empty_points_result_error(exc):
                raise
            warning = "WSAA y WSFEv1 respondieron; ARCA no devolvió puntos de venta en homologación (código 602)."
        tested_fingerprint = credentials.get("fingerprint")
        if connection.environment == "produccion" and not tested_fingerprint:
            from services.fiscal.exceptions import FiscalCredentialError
            raise FiscalCredentialError("No se pudo identificar el certificado usado en la prueba productiva.")
        connection.last_successful_test_at = datetime.utcnow()
        connection.last_successful_test_fingerprint = tested_fingerprint
        _audit(company, "superadmin_fiscal_connection_test", {
            "connection_id": connection.id, "environment": connection.environment,
            "mode": connection.mode, "result": "success", "points_warning": warning,
            "certificate_fingerprint": tested_fingerprint,
        })
        db.session.commit()
        flash(warning or "Prueba completada: WSAA autenticó y WSFEv1 respondió correctamente.", "warning" if warning else "success")
    except FiscalError as exc:
        db.session.rollback()
        _audit(company, "superadmin_fiscal_connection_test", {
            "connection_id": connection.id, "environment": connection.environment,
            "mode": connection.mode, "result": "failed",
            "error_type": type(exc).__name__,
        })
        db.session.commit()
        flash(
            "No se pudo validar la conexión. Revisá el certificado, las autorizaciones "
            "y los registros técnicos; el detalle remoto no se expone en la pantalla.",
            "danger",
        )
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falló prueba ARCA company_id=%s connection_id=%s", company.id, connection.id)
        flash("No se pudo completar la prueba ARCA. Revisá el estado del perfil.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles/<int:connection_id>/seleccionar")
@superadmin_required
def select_connection(company_id, connection_id):
    from app import FiscalConnection, db
    from services.fiscal.connection_service import select_connection as select_ready_profile
    from services.fiscal.exceptions import FiscalError

    company = _company_or_404(company_id)
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company.id).first_or_404()
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    try:
        selected = select_ready_profile(db.session, company_id=company.id, connection_id=connection.id)
        _audit(company, "superadmin_fiscal_connection_selected", {
            "connection_id": selected.id, "mode": selected.mode,
            "environment": selected.environment, "issuer_cuit": selected.issuer_cuit,
        })
        db.session.commit()
        flash("Perfil seleccionado para nuevas emisiones. Los documentos históricos conservan el perfil de origen.", "success")
    except FiscalError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo seleccionar perfil ARCA company_id=%s connection_id=%s", company.id, connection.id)
        flash("No se pudo seleccionar el perfil ARCA.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles/<int:connection_id>/puntos/sincronizar")
@superadmin_required
def sync_points(company_id, connection_id):
    from app import FiscalConnection, FiscalPointOfSale, db
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationError, FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfev1_client import WSFEv1Client

    company = _company_or_404(company_id)
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company.id).first_or_404()
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    try:
        preauthorization_probe = (
            connection.environment == "produccion"
            and not bool(getattr(company, "fiscal_production_enabled", False))
        )
        _, connection = resolve_connection(
            company_id=company.id,
            connection_id=connection.id,
            require_ready=not preauthorization_probe,
        )
        if connection.status != "ready":
            from services.fiscal.exceptions import FiscalConfigurationError
            raise FiscalConfigurationError("El perfil ARCA todavía no está listo.")
        credentials = load_credentials(
            company_id=company.id,
            connection_id=connection.id,
            allow_pre_authorization_probe=preauthorization_probe,
        )
        ticket = get_or_refresh_ticket(
            db.session, company_id=company.id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(),
            allow_pre_authorization_probe=preauthorization_probe,
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        response = WSFEv1Client(environment=connection.environment).available_points(auth=auth)
        result = response.get("ResultGet") or {}
        remote_points = result.get("PtoVenta") or []
        if isinstance(remote_points, dict):
            remote_points = [remote_points]
        existing_points = FiscalPointOfSale.query.filter_by(
            company_id=company.id, connection_id=connection.id
        ).all()
        existing_numbers = {int(point.pos_number) for point in existing_points}
        synced = []
        remotely_inactive = []
        for remote in remote_points:
            try:
                number = int(remote.get("Nro"))
            except (TypeError, ValueError):
                continue
            blocked = str(remote.get("Bloqueado") or "").strip().upper() in {"S", "SI", "TRUE", "1"}
            baja = str(remote.get("FchBaja") or "").strip()
            active = not blocked and baja in {"", "0", "00000000"}
            point = FiscalPointOfSale.query.filter_by(
                company_id=company.id, connection_id=connection.id, pos_number=number
            ).first()
            if point is None:
                db.session.add(FiscalPointOfSale(
                    company_id=company.id, connection_id=connection.id,
                    pos_number=number, description=f"Punto de venta {number}", active=active,
                ))
            else:
                point.active = active
            if not active:
                remotely_inactive.append(number)
            synced.append(number)
        not_returned = sorted(existing_numbers - set(synced))
        deactivated_missing = []
        synced_numbers = set(synced)
        # A successful FEParamGetPtosVenta response is authoritative, including
        # an empty list. Omitted local rows remain as history and retain their
        # branch mapping, but must not remain eligible for future issuance.
        # ARCA's homologation 602 error is handled separately below and changes
        # no local point-of-sale state.
        for local_point in existing_points:
            if local_point.pos_number not in synced_numbers and local_point.active:
                local_point.active = False
                deactivated_missing.append(int(local_point.pos_number))
        _audit(company, "superadmin_fiscal_points_synchronized", {
            "connection_id": connection.id,
            "result": "success",
            "points_count": len(synced),
            "points": synced[:200],
            "remotely_inactive": remotely_inactive[:200],
            "not_returned_deactivated": deactivated_missing[:200],
            "note": (
                "Toda respuesta exitosa de FEParamGetPtosVenta se considera la lista vigente, incluso vacía: "
                "los puntos locales omitidos se desactivan, pero no se eliminan ni pierden su sucursal. "
                "El error 602 de homologación se registra aparte y no modifica puntos locales."
            ),
        })
        db.session.commit()
        if deactivated_missing:
            suffix = (
                f" {len(deactivated_missing)} puntos locales ausentes de la respuesta se desactivaron "
                "sin eliminar su historial ni su sucursal."
            )
        else:
            suffix = ""
        flash(
            f"Sincronización terminada: {len(synced)} puntos recibidos desde ARCA.{suffix}",
            "success",
        )
    except FiscalAuthorizationError as exc:
        if connection.environment == "homologacion" and WSFEv1Client.is_empty_points_result_error(exc):
            _audit(company, "superadmin_fiscal_points_synchronized", {
                "connection_id": connection.id,
                "result": "no_points",
                "arca_error_code": 602,
                "points_count": 0,
                "local_points_changed": False,
                "note": "ARCA no devolvió puntos para homologación. Los registros locales se conservaron sin cambios.",
            })
            db.session.commit()
            flash(
                "ARCA no devolvió puntos de venta en homologación (código 602). "
                "No se modificaron los puntos locales y el resultado quedó auditado.",
                "warning",
            )
        else:
            db.session.rollback()
            _audit(company, "superadmin_fiscal_points_synchronized", {
                "connection_id": connection.id,
                "result": "failed",
                "error_type": type(exc).__name__,
            })
            db.session.commit()
            flash("No se pudieron sincronizar los puntos de venta. Revisá los registros técnicos.", "danger")
    except FiscalError as exc:
        db.session.rollback()
        _audit(company, "superadmin_fiscal_points_synchronized", {
            "connection_id": connection.id,
            "result": "failed",
            "error_type": type(exc).__name__,
        })
        db.session.commit()
        flash("No se pudieron sincronizar los puntos de venta. Revisá los registros técnicos.", "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudieron sincronizar puntos ARCA company_id=%s connection_id=%s", company.id, connection.id)
        flash("No se pudieron sincronizar los puntos de venta.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


@bp.post("/empresas/<int:company_id>/perfiles/<int:connection_id>/puntos/<int:point_id>/sucursal")
@superadmin_required
def assign_point_branch(company_id, connection_id, point_id):
    from app import Branch, FiscalConnection, FiscalPointOfSale, db

    company = _company_or_404(company_id)
    connection = FiscalConnection.query.filter_by(id=connection_id, company_id=company.id).first_or_404()
    point = FiscalPointOfSale.query.filter_by(
        id=point_id, company_id=company.id, connection_id=connection.id
    ).first_or_404()
    if not _step_up():
        return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))
    raw_branch_id = (request.form.get("branch_id") or "").strip()
    branch = None
    if raw_branch_id:
        try:
            branch = Branch.query.filter_by(id=int(raw_branch_id), company_id=company.id).first()
        except (TypeError, ValueError):
            branch = None
        if branch is None:
            abort(404)
    try:
        point.branch_id = branch.id if branch else None
        _audit(company, "superadmin_fiscal_point_branch_updated", {
            "connection_id": connection.id, "point_id": point.id,
            "point_number": point.pos_number, "branch_id": branch.id if branch else None,
            "branch_name": branch.name if branch else None,
        })
        db.session.commit()
        flash("Asociación del punto de venta actualizada.", "success")
    except Exception as exc:
        db.session.rollback()
        from sqlalchemy.exc import IntegrityError
        if isinstance(exc, IntegrityError):
            flash("Esa sucursal ya está asociada a otro punto de venta de este perfil.", "warning")
        else:
            current_app.logger.exception(
                "No se pudo asociar punto de venta company_id=%s connection_id=%s point_id=%s",
                company.id, connection.id, point.id,
            )
            flash("No se pudo guardar la asociación del punto de venta.", "danger")
    return redirect(url_for("fiscal_admin.company_detail", company_id=company.id))


def _active_company_or_404(company_id):
    """Return an active company for isolated DEMO operations, without tenant impersonation."""
    from app import Company

    return Company.query.filter_by(id=int(company_id), active=True).first_or_404()

@bp.get("/demo")
@superadmin_required
def demo_center():
    """Super Admin entry point: list every active tenant for isolated DEMO simulations."""
    from app import Company

    active_companies = (
        Company.query.filter_by(active=True)
        .order_by(Company.name.asc())
        .all()
    )
    return render_template(
        "saas/fiscal_demo.html",
        active_companies=active_companies,
        selected_company=None,
        documents=[],
        request_key=None,
        created_id=None,
    )

@bp.get("/demo/<int:company_id>")
@superadmin_required
def demo_company(company_id):
    """Open any active tenant by explicit ID; never impersonate its users."""
    from app import FiscalDemoDocument

    company = _active_company_or_404(company_id)
    documents = (
        FiscalDemoDocument.query.filter_by(company_id=company.id)
        .order_by(FiscalDemoDocument.created_at.desc(), FiscalDemoDocument.id.desc())
        .limit(50)
        .all()
    )

    import uuid
    from app import Company

    active_companies = (
        Company.query.filter_by(active=True)
        .order_by(Company.name.asc())
        .all()
    )

    return render_template(
        "saas/fiscal_demo.html",
        active_companies=active_companies,
        selected_company=company,
        documents=documents,
        request_key=str(uuid.uuid4()),
        created_id=request.args.get("created", type=int),
    )


@bp.post("/demo/<int:company_id>/crear")
@superadmin_required
def demo_create(company_id):
    """Save an internal synthetic document only in the selected DEMO tenant."""
    import json
    from sqlalchemy.exc import IntegrityError
    from app import FiscalDemoDocument, db
    from services.fiscal.demo_mode import calculate_demo_document, normalize_request_key

    company = _active_company_or_404(company_id)
    try:
        request_key = normalize_request_key(request.form.get("request_key"))
        existing = FiscalDemoDocument.query.filter_by(
            company_id=company.id, request_key=request_key
        ).first()
        if existing is not None:
            flash("Esta simulación ya existía. No se creó un duplicado.", "info")
            return redirect(url_for("fiscal_admin.demo_company", company_id=company.id, created=existing.id))

        descriptions = request.form.getlist("item_description")
        quantities = request.form.getlist("item_quantity")
        unit_prices = request.form.getlist("item_unit_price")
        vat_rates = request.form.getlist("item_vat_rate")
        if not descriptions or not (
            len(descriptions) == len(quantities) == len(unit_prices) == len(vat_rates)
        ):
            raise ValueError("Revisá los renglones: cada uno debe tener descripción, cantidad, precio y alícuota.")

        raw_items = [
            {
                "description": descriptions[index],
                "quantity": quantities[index],
                "unit_price": unit_prices[index],
                "vat_rate": vat_rates[index],
            }
            for index in range(len(descriptions))
        ]
        calculation = calculate_demo_document(request.form.get("document_type"), raw_items)
        concept = (request.form.get("concept") or "productos").strip().lower()
        if concept not in {"productos", "servicios"}:
            raise ValueError("El concepto de la simulación no es válido.")
        receiver_name = (request.form.get("receiver_name") or "").strip()[:160] or "Consumidor de prueba"

        document = FiscalDemoDocument(
            company_id=company.id,
            created_by_user_id=current_user.id,
            request_key=request_key,
            issuer_name_snapshot="StockArMobile - EMISOR FICTICIO DEMO",
            document_type=calculation["document_type"],
            receiver_name=receiver_name,
            concept=concept,
            items_json=json.dumps(calculation["items"], ensure_ascii=False),
            currency_code="ARS",
            net_amount=calculation["net_amount"],
            vat_amount=calculation["vat_amount"],
            total_amount=calculation["total_amount"],
            status="simulated",
        )
        db.session.add(document)
        db.session.flush()
        _audit(company, "superadmin_fiscal_demo_document_created", {
            "demo_document_id": document.id,
            "document_type": document.document_type,
            "total_amount": str(document.total_amount),
            "status": "simulated",
        })
        db.session.commit()
        flash("Simulación guardada en el historial DEMO. No se enviaron datos a ARCA.", "success")
        return redirect(url_for("fiscal_admin.demo_company", company_id=company.id, created=document.id))
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        existing = FiscalDemoDocument.query.filter_by(
            company_id=company.id,
            request_key=(request.form.get("request_key") or "")[:36],
        ).first()
        if existing is not None:
            flash("Esta simulación ya existía. No se creó un duplicado.", "info")
            return redirect(url_for("fiscal_admin.demo_company", company_id=company.id, created=existing.id))
        flash("No se pudo guardar la simulación. Revisá los datos.", "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo guardar simulación fiscal DEMO desde Super Admin company_id=%s", company.id)
        flash("No se pudo guardar la simulación. No se aplicaron cambios.", "danger")
    return redirect(url_for("fiscal_admin.demo_company", company_id=company.id))


@bp.get("/demo/<int:company_id>/<int:demo_document_id>/pdf")
@superadmin_required
def demo_document_pdf(company_id, demo_document_id):
    """Tenant-scoped PDF download using the dedicated non-fiscal DEMO renderer."""
    from app import FiscalDemoDocument
    from services.fiscal.demo_pdf_service import build_fiscal_demo_pdf

    company = _active_company_or_404(company_id)
    document = FiscalDemoDocument.query.filter_by(
        id=demo_document_id,
        company_id=company.id,
    ).first_or_404()
    pdf = build_fiscal_demo_pdf(company=company, document=document)
    return send_file(
        pdf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"stockarmobile-demo-{document.id:08d}.pdf",
    )
