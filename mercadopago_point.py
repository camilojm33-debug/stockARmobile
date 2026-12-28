"""Rutas tenant-scoped para conexión y descubrimiento de Mercado Pago Point.

La creación de órdenes se habilitará cuando exista el ledger persistente Point.
Este blueprint no modifica el webhook ni el checkout de suscripciones/QR.
"""
from __future__ import annotations

import secrets

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from stockarmobile.decorators import company_admin_required, tenant_required
from stockarmobile.extensions import csrf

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
    from flask_login import current_user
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
        "user_id": int(current_user.id),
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



@bp.post("/webhook")
@csrf.exempt
def webhook():
    """Receive Point order events without changing the existing payment webhook."""
    import hashlib
    import json
    from datetime import datetime, timezone
    from decimal import Decimal, InvalidOperation

    from app import MercadoPagoConnection, Payment, PaymentHistory, WebhookEvent, db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService
    from services.mercadopago_service import MercadoPagoService

    payload = request.get_json(silent=True) or {}
    if str(payload.get("type") or "").lower() != "order":
        return jsonify({"received": True, "ignored": True}), 200

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    order_id = str(request.args.get("data.id") or data.get("id") or "").strip()
    request_id = str(request.headers.get("x-request-id") or "").strip()
    signature = str(request.headers.get("x-signature") or "").strip()
    if not order_id or not request_id or not MercadoPagoService().validate_webhook_signature(
        request_id=request_id,
        x_signature=signature,
        data_id=order_id,
    ):
        return jsonify({"error": "Firma de notificación inválida."}), 401

    external_reference = str(data.get("external_reference") or "").strip()
    payment_query = Payment.query.filter_by(provider="mercadopago_point")
    if external_reference:
        payment = payment_query.filter_by(external_reference=external_reference).first()
    else:
        # Some Point events (notably action_required) contain only the order ID.
        payment = payment_query.filter_by(reference=order_id).first()
    if payment is None:
        # Unknown/late notifications are acknowledged but never create a payment.
        current_app.logger.warning("Point webhook references unknown local order_id=%s", order_id)
        return jsonify({"received": True, "matched": False}), 200

    connection = MercadoPagoConnection.query.filter_by(company_id=payment.company_id).first()
    if connection is None or not connection.mp_user_id:
        current_app.logger.error("Point webhook has no seller connection: payment_id=%s", payment.id)
        return jsonify({"error": "No se pudo validar la cuenta receptora."}), 409

    try:
        access_token = MercadoPagoOAuthService().ensure_access_token(company_id=int(payment.company_id))
        order = MercadoPagoPointService().get_order(access_token=access_token, order_id=order_id)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Point webhook order lookup failed: payment_id=%s", payment.id)
        return jsonify({"error": "No se pudo consultar la orden en Mercado Pago."}), 502

    try:
        stored_payment_payload = json.loads(payment.payload_json or "{}")
    except (TypeError, ValueError):
        stored_payment_payload = {}
    stored_order = stored_payment_payload.get("provider_order") if isinstance(stored_payment_payload.get("provider_order"), dict) else {}
    if (
        str(order.get("type") or "").lower() != "point"
        or str(order.get("id") or "") != order_id
        or str(order.get("user_id") or "") != str(connection.mp_user_id or "")
        or str(order.get("external_reference") or "") != str(payment.external_reference or "")
        or (stored_order.get("id") and str(stored_order.get("id")) != order_id)
    ):
        current_app.logger.error("Point webhook account/reference mismatch: payment_id=%s order_id=%s", payment.id, order_id)
        return jsonify({"error": "La orden no coincide con la cuenta o el cobro local."}), 409

    try:
        local_amount = Decimal(str(payment.amount)).quantize(Decimal("0.01"))
        remote_amount = Decimal(str((order.get("transactions") or {}).get("payments", [{}])[0].get("amount"))).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError, IndexError):
        return jsonify({"error": "No se pudo validar el importe de la orden."}), 409
    if not local_amount.is_finite() or not remote_amount.is_finite() or local_amount != remote_amount:
        return jsonify({"error": "El importe de la orden no coincide con el cobro local."}), 409
    if str(order.get("currency") or "ARS").upper() != str(payment.currency or "ARS").upper():
        return jsonify({"error": "La moneda de la orden no coincide con el cobro local."}), 409

    order_status = str(order.get("status") or "").lower()
    payments = (order.get("transactions") or {}).get("payments") or []
    payment_status = str((payments[0] if payments else {}).get("status") or "").lower()
    payment_detail = str((payments[0] if payments else {}).get("status_detail") or "").lower()
    if order_status == "processed" and payment_status == "processed" and payment_detail == "accredited":
        new_status = "approved"
    else:
        new_status = {
            "failed": "rejected",
            "canceled": "cancelled",
            "expired": "expired",
            "action_required": "action_required",
            "refunded": "refunded",
        }.get(order_status, "pending")

    updated_at = str(order.get("last_updated_date") or payload.get("date_created") or "")
    event_key = "mp_point_order_" + hashlib.sha256(
        f"{order_id}:{order_status}:{updated_at}".encode("utf-8")
    ).hexdigest()
    if WebhookEvent.query.filter_by(event_key=event_key).first():
        return jsonify({"received": True, "duplicate": True}), 200

    try:
        event = WebhookEvent(
            provider="mercadopago_point",
            event_key=event_key,
            event_type=str(payload.get("action") or f"order.{order_status}")[:80],
            status="processed",
            payload_json=json.dumps(payload, ensure_ascii=False),
        )
        db.session.add(event)

        current_status = str(payment.status or "").lower()
        terminal_states = {"approved", "rejected", "cancelled", "expired", "refunded"}
        if current_status == "refunded":
            pass
        elif current_status == "approved" and new_status != "refunded":
            pass
        elif current_status in {"rejected", "cancelled", "expired"} and new_status in {"pending", "action_required"}:
            pass
        else:
            payment.status = new_status
        if new_status == "approved" and payment.paid_at is None:
            payment.paid_at = datetime.now(timezone.utc).replace(tzinfo=None)
        stored = json.loads(payment.payload_json or "{}")
        stored["state"] = new_status
        stored["provider_order"] = order
        payment.payload_json = json.dumps(stored, ensure_ascii=False)
        db.session.add(PaymentHistory(
            payment_id=payment.id,
            company_id=payment.company_id,
            event=f"point_order_{order_status}"[:80],
            detail=f"Mercado Pago Point order {order_id}: {order_status}/{payment_detail}"[:1000],
            source="mercadopago_point",
            event_id=event_key,
            payload_json=json.dumps(payload, ensure_ascii=False),
            status=new_status,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Point webhook persistence failed: payment_id=%s", payment.id)
        return jsonify({"error": "No se pudo registrar la notificación Point."}), 500

    return jsonify({"received": True, "status": new_status}), 200
