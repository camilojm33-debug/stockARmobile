"""Rutas tenant-scoped para conexión y descubrimiento de Mercado Pago Point.

La creación de órdenes se habilitará cuando exista el ledger persistente Point.
Este blueprint no modifica el webhook ni el checkout de suscripciones/QR.
"""
from __future__ import annotations

import secrets

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from stockarmobile.decorators import company_admin_required, tenant_required

bp = Blueprint("mercadopago_point", __name__)
OAUTH_SESSION_KEY = "mercadopago_point_oauth_pending"


def _company_id():
    from app import get_current_company_id

    return get_current_company_id()


@bp.get("/")
@tenant_required
@company_admin_required
def index():
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    service = MercadoPagoOAuthService()
    connection = service.get_connection(_company_id())
    ready, missing = service.oauth_config_status()
    return render_template(
        "mercadopago_point/index.html",
        connection=service.summarize_connection(connection),
        oauth_ready=ready,
        missing_oauth_config=missing,
    )


@bp.get("/connect")
@tenant_required
@company_admin_required
def connect():
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    service = MercadoPagoOAuthService()
    ready, missing = service.oauth_config_status()
    if not ready:
        current_app.logger.warning("Point OAuth unavailable: missing configuration keys=%s", missing)
        flash("La conexión de Mercado Pago no está configurada todavía. Contactá al administrador.", "warning")
        return redirect(url_for("mercadopago_point.index"))

    state = service.oauth_state()
    company_id = int(_company_id())
    session[OAUTH_SESSION_KEY] = {
        "state": state,
        "company_id": company_id,
        "user_id": int(current_app.login_manager._login_view and __import__("flask_login").current_user.id),
    }
    redirect_uri = service.oauth_redirect_uri(service.default_oauth_redirect_uri())
    return redirect(service.build_authorization_url(state=state, redirect_uri=redirect_uri))


@bp.get("/callback")
@tenant_required
@company_admin_required
def callback():
    from flask_login import current_user
    from app import db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    pending = session.pop(OAUTH_SESSION_KEY, None)
    returned_state = str(request.args.get("state") or "")
    if not isinstance(pending, dict) or not secrets.compare_digest(
        str(pending.get("state") or ""), returned_state
    ):
        abort(400, description="La autorización de Mercado Pago venció o no es válida. Volvé a conectar la cuenta.")

    if int(pending.get("company_id") or 0) != int(_company_id()) or int(pending.get("user_id") or 0) != int(current_user.id):
        abort(403, description="La autorización de Mercado Pago pertenece a otra sesión o empresa.")

    if request.args.get("error"):
        flash("Mercado Pago canceló la autorización. No se modificó la conexión.", "warning")
        return redirect(url_for("mercadopago_point.index"))

    code = str(request.args.get("code") or "").strip()
    if not code:
        abort(400, description="Mercado Pago no devolvió el código de autorización.")

    service = MercadoPagoOAuthService()
    redirect_uri = service.oauth_redirect_uri(service.default_oauth_redirect_uri())
    try:
        token_payload = service.exchange_code(code=code, redirect_uri=redirect_uri)
        access_token = str(token_payload.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError("OAuth response did not include an access token")
        profile = service.fetch_user_profile(access_token=access_token)
        service.save_connection(company_id=int(_company_id()), token_payload=token_payload, profile=profile)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Mercado Pago Point OAuth callback failed for company_id=%s", _company_id())
        flash("No se pudo completar la conexión con Mercado Pago. Revisá la cuenta e intentá nuevamente.", "danger")
        return redirect(url_for("mercadopago_point.index"))

    flash("Cuenta de Mercado Pago conectada correctamente.", "success")
    return redirect(url_for("mercadopago_point.index"))


@bp.post("/disconnect")
@tenant_required
@company_admin_required
def disconnect():
    from app import db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    try:
        MercadoPagoOAuthService().disconnect(company_id=int(_company_id()))
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Mercado Pago Point disconnect failed for company_id=%s", _company_id())
        flash("No se pudo desconectar la cuenta de Mercado Pago.", "danger")
    else:
        flash("Cuenta de Mercado Pago desconectada.", "success")
    return redirect(url_for("mercadopago_point.index"))


@bp.get("/terminals")
@tenant_required
@company_admin_required
def terminals():
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService, MercadoPagoPointError

    company_id = int(_company_id())
    try:
        access_token = MercadoPagoOAuthService().ensure_access_token(company_id=company_id)
        response = MercadoPagoPointService().list_terminals(
            access_token=access_token,
            limit=request.args.get("limit", 50, type=int),
            offset=request.args.get("offset", 0, type=int),
            store_id=request.args.get("store_id"),
            pos_id=request.args.get("pos_id"),
        )
    except (RuntimeError, ValueError, MercadoPagoPointError) as exc:
        current_app.logger.warning("Point terminal listing failed: company_id=%s error_type=%s", company_id, type(exc).__name__)
        return jsonify({"success": False, "error": "No se pudieron consultar las terminales de esta cuenta de Mercado Pago."}), 502

    data = response.get("data") if isinstance(response.get("data"), dict) else {}
    rows = data.get("terminals") if isinstance(data.get("terminals"), list) else []
    terminals_pdv = [
        {
            "id": str(row.get("id") or ""),
            "pos_id": str(row.get("pos_id") or ""),
            "store_id": str(row.get("store_id") or ""),
            "external_pos_id": str(row.get("external_pos_id") or ""),
            "operating_mode": str(row.get("operating_mode") or "").upper(),
        }
        for row in rows
        if isinstance(row, dict) and str(row.get("operating_mode") or "").upper() == "PDV"
    ]
    return jsonify({
        "success": True,
        "terminals": terminals_pdv,
        "excluded_non_pdv": len(rows) - len(terminals_pdv),
        "paging": response.get("paging") if isinstance(response.get("paging"), dict) else {},
    })
