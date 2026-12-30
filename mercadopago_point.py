"""Rutas tenant-scoped para conexión y descubrimiento de Mercado Pago Point.

El cobro Point se integra al ledger local existente y al proceso POS de ventas.
Este blueprint no modifica el checkout de suscripciones/QR.
"""
from __future__ import annotations

import json
import secrets

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from stockarmobile.decorators import company_admin_required, tenant_required

bp = Blueprint("mercadopago_point", __name__)
OAUTH_SESSION_KEY = "mercadopago_point_oauth_pending"


def _company_id():
    from app import get_current_company_id
    from flask import g
    from flask_login import current_user

    return getattr(g, "current_company_id", None) or get_current_company_id(current_user)


def _require_company_pin():
    """Keep Point account and terminal administration inside the Mi Empresa PIN boundary."""
    from company_billing import _is_pin_verified

    company_id = _company_id()
    if company_id and _is_pin_verified(int(company_id)):
        return None
    flash("Validá el PIN de Mi Empresa para administrar Mercado Pago Point.", "warning")
    return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))


@bp.get("/")
@tenant_required
@company_admin_required
def index():
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    service = MercadoPagoOAuthService()
    connection = service.get_connection(_company_id())
    ready, missing = service.oauth_config_status()
    try:
        metadata = json.loads(connection.metadata_json or "{}") if connection else {}
    except (TypeError, ValueError):
        metadata = {}
    point_config = metadata.get("point") if isinstance(metadata.get("point"), dict) else {}
    terminal_bindings = point_config.get("terminal_bindings") if isinstance(point_config.get("terminal_bindings"), dict) else {}
    terminal_binding_count = sum(
        1 for binding in terminal_bindings.values()
        if isinstance(binding, dict) and str(binding.get("terminal_id") or "").strip()
    )
    return render_template(
        "mercadopago_point/index.html",
        connection=service.summarize_connection(connection),
        oauth_ready=ready,
        missing_oauth_config=missing,
        terminal_binding_count=terminal_binding_count,
    )


@bp.get("/connect")
@tenant_required
@company_admin_required
def connect():
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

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
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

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
        from app import MercadoPagoConnection, Payment
        existing_connection = MercadoPagoConnection.query.filter_by(company_id=int(_company_id())).first()
        previous_seller_id = str(getattr(existing_connection, "mp_user_id", "") or "")
        new_seller_id = str(profile.get("id") or "")
        try:
            previous_metadata = json.loads(existing_connection.metadata_json or "{}") if existing_connection else {}
        except (TypeError, ValueError):
            previous_metadata = {}
        previous_point_settings = previous_metadata.get("point") if isinstance(previous_metadata, dict) else None
        if previous_seller_id and new_seller_id and previous_seller_id != new_seller_id:
            from datetime import datetime, timedelta
            recent_cutoff = datetime.utcnow() - timedelta(days=90)
            protected_orders = Payment.query.filter(
                Payment.company_id == int(_company_id()),
                Payment.provider == "mercadopago_point",
                Payment.status.in_(["processing", "uncertain", "pending", "action_required", "approved"]),
                Payment.created_at >= recent_cutoff,
            ).count()
            if protected_orders:
                raise RuntimeError("No se puede cambiar la cuenta Point mientras existan órdenes pendientes o pagos dentro del período de reembolso.")
        service.save_connection(company_id=int(_company_id()), token_payload=token_payload, profile=profile)
        refreshed_connection = service.get_connection(int(_company_id()))
        if previous_seller_id and previous_seller_id == new_seller_id and isinstance(previous_point_settings, dict) and refreshed_connection is not None:
            try:
                refreshed_metadata = json.loads(refreshed_connection.metadata_json or "{}")
            except (TypeError, ValueError):
                refreshed_metadata = {}
            if not isinstance(refreshed_metadata, dict):
                refreshed_metadata = {}
            refreshed_metadata["point"] = previous_point_settings
            refreshed_connection.metadata_json = json.dumps(refreshed_metadata, ensure_ascii=False)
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
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    from app import Payment, db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    from datetime import datetime, timedelta
    recent_cutoff = datetime.utcnow() - timedelta(days=90)
    protected = Payment.query.filter(
        Payment.company_id == int(_company_id()),
        Payment.provider == "mercadopago_point",
        db.or_(
            Payment.status.in_(["processing", "uncertain", "pending", "action_required"]),
            db.and_(Payment.status == "approved", Payment.created_at >= recent_cutoff),
        ),
    ).count()
    if protected:
        flash("No se puede desconectar esta cuenta mientras existan cobros Point pendientes o pagos dentro del período de reembolso de 90 días.", "warning")
        return redirect(url_for("mercadopago_point.index"))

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
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    from app import Branch, CashRegister
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService, MercadoPagoPointError

    company_id = int(_company_id())
    try:
        access_token = MercadoPagoOAuthService().ensure_access_token(company_id=company_id)
        response = MercadoPagoPointService().list_all_terminals(
            access_token=access_token,
            store_id=request.args.get("store_id"),
            pos_id=request.args.get("pos_id"),
        )
    except (RuntimeError, ValueError, MercadoPagoPointError) as exc:
        status_code = getattr(exc, "status_code", None)
        provider_error_code = getattr(exc, "error_code", None)
        current_app.logger.warning(
            "Point terminal listing failed: company_id=%s error_type=%s http_status=%s provider_error_code=%s",
            company_id,
            type(exc).__name__,
            status_code if status_code is not None else "n/a",
            provider_error_code or "n/a",
        )
        if status_code is not None:
            flash(
                f"No se pudieron consultar las terminales. Mercado Pago respondió HTTP {status_code}. "
                "Revisá la autorización Point de la cuenta.",
                "danger",
            )
        else:
            flash("No se pudieron consultar las terminales de esta cuenta de Mercado Pago.", "danger")
        return redirect(url_for("mercadopago_point.index"))

    data = response.get("data") if isinstance(response.get("data"), dict) else {}
    rows = data.get("terminals") if isinstance(data.get("terminals"), list) else []
    terminal_rows = [
        {
            "id": str(row.get("id") or ""),
            "pos_id": str(row.get("pos_id") or ""),
            "store_id": str(row.get("store_id") or ""),
            "external_pos_id": str(row.get("external_pos_id") or ""),
            "operating_mode": str(row.get("operating_mode") or "").upper(),
        }
        for row in rows
        if isinstance(row, dict)
    ]
    terminals_pdv = [row for row in terminal_rows if row["operating_mode"] == "PDV"]
    terminals_other_modes = [row for row in terminal_rows if row["operating_mode"] != "PDV"]
    branches = Branch.query.filter_by(company_id=company_id, active=True).order_by(Branch.name.asc()).all()
    registers = CashRegister.query.filter_by(company_id=company_id, active=True).order_by(CashRegister.name.asc()).all()
    connection = MercadoPagoOAuthService().get_connection(company_id)
    try:
        metadata = json.loads(connection.metadata_json or "{}") if connection else {}
    except (TypeError, ValueError):
        metadata = {}
    point_config = metadata.get("point") if isinstance(metadata.get("point"), dict) else {}
    terminal_bindings = point_config.get("terminal_bindings") if isinstance(point_config.get("terminal_bindings"), dict) else {}
    return render_template(
        "mercadopago_point/terminals.html",
        terminals=terminals_pdv,
        terminals_other_modes=terminals_other_modes,
        branches=branches,
        registers=registers,
        terminal_bindings=terminal_bindings,
    )


@bp.post("/terminals/configure-pdv")
@tenant_required
@company_admin_required
def configure_terminal_pdv():
    """Configura en PDV una terminal que ya pertenece a la cuenta MP de esta empresa."""
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointError, MercadoPagoPointService

    company_id = int(_company_id())
    terminal_id = str(request.form.get("terminal_id") or "").strip()
    if not terminal_id:
        abort(400, description="Seleccioná una terminal Point.")

    oauth = MercadoPagoOAuthService()
    point = MercadoPagoPointService()
    try:
        access_token = oauth.ensure_access_token(company_id=company_id)
        listing = point.list_all_terminals(access_token=access_token)
        rows = ((listing.get("data") or {}).get("terminals") or [])
        terminal = next(
            (row for row in rows if isinstance(row, dict) and str(row.get("id") or "") == terminal_id),
            None,
        )
        if terminal is None:
            abort(404, description="La terminal ya no aparece en la cuenta de Mercado Pago conectada. Actualizá el listado.")
        current_mode = str(terminal.get("operating_mode") or "").strip().upper()
        if current_mode == "PDV":
            flash("Esta terminal ya está configurada en modo PDV.", "success")
            return redirect(url_for("mercadopago_point.terminals"))
        if current_mode not in {"STANDALONE", "UNDEFINED"}:
            flash(
                f"La terminal está en modo {current_mode or 'desconocido'}. No la cambiamos automáticamente para no alterar una configuración integrada existente.",
                "warning",
            )
            return redirect(url_for("mercadopago_point.terminals"))

        store_id = str(terminal.get("store_id") or "").strip()
        pos_id = str(terminal.get("pos_id") or "").strip()
        if not store_id or not pos_id:
            flash(
                "Antes de activar el modo PDV, asociá esta terminal a una sucursal y una caja de Mercado Pago desde la app de Mercado Pago: encendé el Point, escaneá el QR y elegí la sucursal y caja correspondientes.",
                "warning",
            )
            return redirect(url_for("mercadopago_point.terminals"))

        result = point.set_terminal_operating_mode(
            access_token=access_token,
            terminal_id=terminal_id,
            operating_mode="PDV",
        )
        configured = next(
            (
                row for row in (result.get("terminals") or [])
                if isinstance(row, dict) and str(row.get("id") or "") == terminal_id
            ),
            None,
        )
        if configured and str(configured.get("operating_mode") or "").upper() == "PDV":
            flash(
                "Mercado Pago confirmó el modo PDV. Reiniciá la terminal Point para aplicar el cambio y luego actualizá el listado.",
                "success",
            )
        else:
            refreshed = point.list_all_terminals(access_token=access_token)
            refreshed_rows = ((refreshed.get("data") or {}).get("terminals") or [])
            refreshed_terminal = next(
                (row for row in refreshed_rows if isinstance(row, dict) and str(row.get("id") or "") == terminal_id),
                None,
            )
            if refreshed_terminal and str(refreshed_terminal.get("operating_mode") or "").upper() == "PDV":
                flash(
                    "Mercado Pago confirmó el modo PDV. Reiniciá la terminal Point para aplicar el cambio y luego actualizá el listado.",
                    "success",
                )
            else:
                flash(
                    "Mercado Pago recibió la solicitud de configuración, pero el listado todavía no confirma el modo PDV. Reiniciá la terminal y volvé a actualizar.",
                    "warning",
                )
    except (RuntimeError, ValueError, MercadoPagoPointError) as exc:
        current_app.logger.warning(
            "Point terminal mode setup failed: company_id=%s terminal_id_suffix=%s error_type=%s http_status=%s provider_error_code=%s",
            company_id,
            terminal_id[-8:],
            type(exc).__name__,
            getattr(exc, "status_code", None) if getattr(exc, "status_code", None) is not None else "n/a",
            getattr(exc, "error_code", None) or "n/a",
        )
        message = str(exc)
        if isinstance(exc, MercadoPagoPointError) and exc.status_code:
            message = f"Mercado Pago rechazó la configuración de la terminal (HTTP {exc.status_code})."
        flash(message or "No se pudo configurar la terminal Point en modo PDV.", "danger")

    return redirect(url_for("mercadopago_point.terminals"))


@bp.post("/terminals/select")
@tenant_required
@company_admin_required
def select_terminal():
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    import json
    from app import Branch, CashRegister, db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService

    company_id = int(_company_id())
    terminal_id = str(request.form.get("terminal_id") or "").strip()
    branch_id = request.form.get("branch_id", type=int)
    register_id = request.form.get("cash_register_id", type=int)
    if not terminal_id or not branch_id:
        abort(400, description="Seleccioná una terminal y una sucursal.")
    branch = Branch.query.filter_by(id=branch_id, company_id=company_id, active=True).first()
    if branch is None:
        abort(403, description="La sucursal no pertenece a esta empresa.")
    register = None
    if register_id:
        register = CashRegister.query.filter_by(
            id=register_id,
            company_id=company_id,
            branch_id=branch_id,
            active=True,
        ).first()
        if register is None:
            abort(403, description="La caja no pertenece a la sucursal seleccionada.")

    oauth = MercadoPagoOAuthService()
    access_token = oauth.ensure_access_token(company_id=company_id)
    response = MercadoPagoPointService().list_all_terminals(access_token=access_token)
    rows = ((response.get("data") or {}).get("terminals") or [])
    terminal = next(
        (row for row in rows if isinstance(row, dict) and str(row.get("id") or "") == terminal_id),
        None,
    )
    if terminal is None or str(terminal.get("operating_mode") or "").upper() != "PDV":
        abort(400, description="La terminal no pertenece a esta cuenta o no está configurada en modo PDV.")

    connection = oauth.get_connection(company_id)
    if connection is None or connection.status != "connected":
        abort(409, description="Conectá primero la cuenta de Mercado Pago de esta empresa.")
    try:
        metadata = json.loads(connection.metadata_json or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    point_config = metadata.get("point")
    if not isinstance(point_config, dict):
        point_config = {}
        metadata["point"] = point_config
    bindings = point_config.get("terminal_bindings")
    if not isinstance(bindings, dict):
        bindings = {}
        point_config["terminal_bindings"] = bindings
    binding_key = f"{branch_id}:{register_id or 0}"
    if any(
        str(binding.get("terminal_id") or "") == terminal_id and key != binding_key
        for key, binding in bindings.items()
        if isinstance(binding, dict)
    ):
        abort(409, description="Esta terminal ya está vinculada a otra caja de StockArMobile.")
    bindings[binding_key] = {
        "terminal_id": terminal_id,
        "store_id": str(terminal.get("store_id") or ""),
        "pos_id": str(terminal.get("pos_id") or ""),
        "external_pos_id": str(terminal.get("external_pos_id") or ""),
        "branch_id": branch_id,
        "cash_register_id": register_id or None,
    }
    connection.metadata_json = json.dumps(metadata, ensure_ascii=False)
    db.session.commit()
    flash(f"Terminal Point vinculada a {branch.name}" + (f" / {register.name}." if register else "."), "success")
    return redirect(url_for("mercadopago_point.terminals"))


@bp.post("/orders/<int:payment_id>/cancel")
@tenant_required
@company_admin_required
def cancel_order(payment_id):
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    import json
    from app import Payment, db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService

    company_id = int(_company_id())
    payment = Payment.query.filter_by(
        id=payment_id,
        company_id=company_id,
        provider="mercadopago_point",
    ).with_for_update().first_or_404()
    if str(payment.status or "").lower() not in {"pending", "action_required"}:
        abort(409, description="Solo se pueden cancelar cobros Point todavía no pagados.")
    try:
        stored = json.loads(payment.payload_json or "{}")
    except (TypeError, ValueError):
        stored = {}
    order = stored.get("provider_order") if isinstance(stored.get("provider_order"), dict) else {}
    order_id = str(order.get("id") or payment.reference or "").strip()
    if not order_id:
        abort(409, description="El intento no tiene una orden confirmada. Primero debe conciliarse con Mercado Pago.")
    access_token = MercadoPagoOAuthService().ensure_access_token(company_id=company_id)
    point = MercadoPagoPointService()
    point.cancel_order(
        access_token=access_token,
        order_id=order_id,
        idempotency_key=f"point-cancel-{payment.id}",
    )
    confirmed = point.get_order(access_token=access_token, order_id=order_id)
    if str(confirmed.get("status") or "").lower() != "canceled":
        abort(409, description="Mercado Pago todavía no confirmó la cancelación.")
    payment.status = "cancelled"
    stored["state"] = "cancelled"
    stored["provider_order"] = confirmed
    payment.payload_json = json.dumps(stored, ensure_ascii=False)
    db.session.commit()
    flash("Cobro Point cancelado correctamente.", "success")
    return redirect(url_for("mercadopago_point.index"))


@bp.post("/orders/<int:payment_id>/refund")
@tenant_required
@company_admin_required
def refund_order(payment_id):
    pin_response = _require_company_pin()
    if pin_response is not None:
        return pin_response

    import hashlib
    import json
    from decimal import Decimal, InvalidOperation

    from app import MercadoPagoConnection, Payment, PaymentHistory, db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService

    company_id = int(_company_id())
    payload = request.get_json(silent=True) or {}
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    if not idempotency_key or len(idempotency_key) > 128:
        abort(400, description="Se requiere una clave de idempotencia para el reembolso.")
    key_hash = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    payment = Payment.query.filter_by(
        id=payment_id,
        company_id=company_id,
        provider="mercadopago_point",
    ).with_for_update().first_or_404()
    if str(payment.status or "").lower() not in {"approved", "refunded"}:
        abort(409, description="Solo se pueden reembolsar cobros Point aprobados.")
    try:
        stored = json.loads(payment.payload_json or "{}")
    except (TypeError, ValueError):
        stored = {}
    order = stored.get("provider_order") if isinstance(stored.get("provider_order"), dict) else {}
    order_id = str(order.get("id") or "").strip()
    if not order_id:
        abort(409, description="No se encontró la orden Point para reembolsar.")

    attempts = stored.setdefault("refund_attempts", [])
    if any(item.get("key_hash") == key_hash for item in attempts if isinstance(item, dict)):
        abort(409, description="Esta clave de reembolso ya fue utilizada. Consultá el estado antes de volver a intentar.")

    connection = MercadoPagoConnection.query.filter_by(company_id=company_id).first()
    if connection is None or not connection.mp_user_id:
        abort(409, description="No se pudo validar la cuenta receptora del cobro.")
    oauth = MercadoPagoOAuthService()
    access_token = oauth.ensure_access_token(company_id=company_id)
    point = MercadoPagoPointService()
    remote_order = point.get_order(access_token=access_token, order_id=order_id)
    stored_immutable = stored.get("immutable") if isinstance(stored.get("immutable"), dict) else {}
    remote_config = remote_order.get("config") if isinstance(remote_order.get("config"), dict) else {}
    remote_point_config = remote_config.get("point") if isinstance(remote_config.get("point"), dict) else {}
    if (
        str(remote_order.get("user_id") or "") != str(connection.mp_user_id or "")
        or str(remote_order.get("type") or "").lower() != "point"
        or str(remote_order.get("external_reference") or "") != str(payment.external_reference or "")
        or (stored_immutable.get("terminal_id") and str(remote_point_config.get("terminal_id") or "") != str(stored_immutable.get("terminal_id")))
        or str(remote_order.get("status") or "").lower() != "processed"
    ):
        abort(409, description="La orden no pertenece a esta cuenta o no admite reembolsos.")

    payments = (remote_order.get("transactions") or {}).get("payments") or []
    if not payments:
        abort(409, description="La orden no contiene una transacción reembolsable.")
    provider_payment = payments[0]
    transaction_id = str(provider_payment.get("id") or "").strip()
    try:
        requested_amount = Decimal(str(payload.get("amount"))).quantize(Decimal("0.01")) if payload.get("amount") not in (None, "") else None
        original_amount = Decimal(str(provider_payment.get("amount") or payment.amount)).quantize(Decimal("0.01"))
        local_amount = Decimal(str(payment.amount)).quantize(Decimal("0.01"))
        refunds = (remote_order.get("transactions") or {}).get("refunds") or []
        refunded_amount = sum(
            (
                Decimal(str(refund.get("amount") or "0")).quantize(Decimal("0.01"))
                for refund in refunds
                if str(refund.get("status") or "").lower() in {"processed", "processing"}
            ),
            Decimal("0.00"),
        )
    except (InvalidOperation, TypeError, ValueError):
        abort(409, description="No se pudo validar el importe disponible para reembolsar.")

    if original_amount != local_amount or str(remote_order.get("currency") or "ARS").upper() != str(payment.currency or "ARS").upper():
        abort(409, description="El importe o la moneda de la orden no coincide con el registro local.")
    remaining = original_amount - refunded_amount
    if remaining <= 0:
        abort(409, description="La orden ya fue reembolsada completamente.")

    # An earlier timeout/submission must be reconciled before another refund.
    refund_rows = [item for item in refunds if isinstance(item, dict)]
    for previous in attempts:
        if not isinstance(previous, dict) or previous.get("state") not in {"processing", "uncertain", "submitted"}:
            continue
        previous_response = previous.get("provider_response") if isinstance(previous.get("provider_response"), dict) else {}
        previous_refund_id = str(previous_response.get("id") or "")
        try:
            previous_count = max(0, int(previous.get("refund_count_before") or 0))
        except (TypeError, ValueError):
            previous_count = 0
        new_refund_rows = refund_rows[previous_count:]
        matched = bool(previous_refund_id and any(
            str(row.get("id") or "") == previous_refund_id
            and str(row.get("status") or "").lower() == "processed"
            for row in new_refund_rows
        ))
        if previous.get("amount") == "FULL" and str(remote_order.get("status") or "").lower() == "refunded":
            matched = bool(refund_rows) and all(
                str(row.get("status") or "").lower() == "processed" for row in refund_rows
            )
        if not matched and previous.get("amount") not in (None, "FULL"):
            try:
                previous_amount = Decimal(str(previous.get("amount"))).quantize(Decimal("0.01"))
                matched = any(
                    Decimal(str(row.get("amount") or "0")).quantize(Decimal("0.01")) == previous_amount
                    and str(row.get("status") or "").lower() == "processed"
                    for row in new_refund_rows
                )
            except (InvalidOperation, TypeError, ValueError):
                matched = False
        if matched:
            previous["state"] = "confirmed"
        else:
            abort(409, description="Hay un reembolso anterior pendiente de conciliación. No se iniciará otro.")

    if requested_amount is not None and (
        not requested_amount.is_finite()
        or requested_amount <= 0
        or requested_amount > remaining
        or requested_amount >= original_amount
    ):
        abort(400, description="El importe parcial debe ser mayor que cero, menor que el importe original y no superar el saldo reembolsable.")
    if requested_amount is None and refunded_amount > 0:
        abort(409, description="La orden ya tiene reembolsos parciales. Indicá el importe restante para completar la devolución.")
    from datetime import datetime, timedelta
    if payment.created_at and payment.created_at < datetime.utcnow() - timedelta(days=90):
        abort(409, description="El plazo de reembolso de Mercado Pago puede haber vencido (90 días).")

    attempt = {
        "key_hash": key_hash,
        "amount": format(requested_amount, ".2f") if requested_amount is not None else "FULL",
        "state": "processing",
        "refund_count_before": len(refund_rows),
        "requested_at": datetime.utcnow().isoformat(),
    }
    attempts.append(attempt)
    stored["refund_attempts"] = attempts
    payment.payload_json = json.dumps(stored, ensure_ascii=False)
    db.session.commit()

    try:
        result = point.refund_order(
            access_token=access_token,
            order_id=order_id,
            idempotency_key=f"point-refund-{payment.id}-{key_hash[:48]}",
            transaction_id=transaction_id if requested_amount is not None else None,
            amount=requested_amount,
        )
        confirmed = point.get_order(access_token=access_token, order_id=order_id)
    except Exception as exc:
        try:
            stored = json.loads(payment.payload_json or "{}")
        except (TypeError, ValueError):
            stored = {}
        for item in stored.get("refund_attempts", []):
            if isinstance(item, dict) and item.get("key_hash") == key_hash:
                item["state"] = "uncertain"
                item["error_type"] = type(exc).__name__
        payment.payload_json = json.dumps(stored, ensure_ascii=False)
        db.session.commit()
        current_app.logger.exception("Point refund result uncertain: payment_id=%s", payment.id)
        return jsonify({"success": False, "status": "uncertain", "message": "El reembolso quedó pendiente de conciliación. No lo repitas con otra clave."}), 502

    try:
        stored = json.loads(payment.payload_json or "{}")
    except (TypeError, ValueError):
        stored = {}
    confirmed_refunds = [
        item for item in ((confirmed.get("transactions") or {}).get("refunds") or [])
        if isinstance(item, dict)
    ]
    order_refunded = str(confirmed.get("status") or "").lower() == "refunded"
    attempt_refund_count = len(refunds)
    new_refunds = confirmed_refunds[attempt_refund_count:]
    result_refund_id = str(result.get("id") or "")
    refund_confirmed = bool(result_refund_id and any(
        str(item.get("id") or "") == result_refund_id
        and str(item.get("status") or "").lower() == "processed"
        for item in new_refunds
    ))
    if not refund_confirmed and requested_amount is not None:
        refund_confirmed = any(
            Decimal(str(item.get("amount") or "0")).quantize(Decimal("0.01")) == requested_amount
            and str(item.get("status") or "").lower() == "processed"
            for item in new_refunds
        )
    if requested_amount is None and order_refunded:
        refund_confirmed = bool(confirmed_refunds) and all(
            str(item.get("status") or "").lower() == "processed" for item in confirmed_refunds
        )
    for item in stored.get("refund_attempts", []):
        if isinstance(item, dict) and item.get("key_hash") == key_hash:
            item["state"] = "confirmed" if refund_confirmed else "submitted"
            item["provider_response"] = result
    stored["provider_order"] = confirmed
    if order_refunded and refund_confirmed:
        payment.status = "refunded"
        stored["state"] = "refunded"
    else:
        stored["state"] = "partially_refunded" if refund_confirmed else "refund_pending"
    payment.payload_json = json.dumps(stored, ensure_ascii=False)
    db.session.add(PaymentHistory(
        payment_id=payment.id,
        company_id=payment.company_id,
        event="point_order_refund",
        detail=f"Reembolso Point solicitado para order {order_id}",
        source="mercadopago_point",
        event_id=f"point_refund_{payment.id}_{key_hash[:48]}",
        payload_json=json.dumps(result, ensure_ascii=False),
        status=str(confirmed.get("status") or "processed"),
    ))
    db.session.commit()
    return jsonify({
        "success": True,
        "status": str(confirmed.get("status") or result.get("status") or "processing"),
        "order_id": order_id,
        "refunds": (confirmed.get("transactions") or {}).get("refunds") or [],
    }), 200


def process_point_order_webhook():
    """Receive Point order events without changing the existing payment webhook."""
    import hashlib
    import json
    import os
    from datetime import datetime, timezone
    from decimal import Decimal, InvalidOperation

    from app import MercadoPagoConnection, Payment, PaymentHistory, WebhookEvent, db
    from sqlalchemy.exc import IntegrityError
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService

    payload = request.get_json(silent=True) or {}
    if str(payload.get("type") or "").lower() != "order":
        return jsonify({"received": True, "ignored": True}), 200

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    order_id = str(request.args.get("data.id") or data.get("id") or "").strip()
    request_id = str(request.headers.get("x-request-id") or "").strip()
    signature = str(request.headers.get("x-signature") or "").strip()
    try:
        signature_max_age = float(
            current_app.config.get("MP_WEBHOOK_MAX_AGE_SECONDS")
            or os.environ.get("MP_WEBHOOK_MAX_AGE_SECONDS")
            or 300
        )
    except (TypeError, ValueError):
        signature_max_age = 300
    point_webhook_secret = current_app.config.get("WEBHOOK_SECRET") or current_app.config.get("MP_WEBHOOK_SECRET") or os.environ.get("WEBHOOK_SECRET") or os.environ.get("MP_WEBHOOK_SECRET", "")
    if not order_id or not request_id or not MercadoPagoPointService.validate_webhook_signature(
        secret=point_webhook_secret,
        request_id=request_id,
        x_signature=signature,
        data_id=order_id,
        max_age_seconds=signature_max_age,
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
    immutable = stored_payment_payload.get("immutable") if isinstance(stored_payment_payload.get("immutable"), dict) else {}
    expected_terminal_id = str(immutable.get("terminal_id") or "")
    order_config = order.get("config") if isinstance(order.get("config"), dict) else {}
    point_config = order_config.get("point") if isinstance(order_config.get("point"), dict) else {}
    actual_terminal_id = str(point_config.get("terminal_id") or "")
    if (
        str(order.get("type") or "").lower() != "point"
        or str(order.get("id") or "") != order_id
        or str(order.get("user_id") or "") != str(connection.mp_user_id or "")
        or str(order.get("external_reference") or "") != str(payment.external_reference or "")
        or (stored_order.get("id") and str(stored_order.get("id")) != order_id)
        or (expected_terminal_id and actual_terminal_id != expected_terminal_id)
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
        f"{payment.company_id}:{order_id}:{order_status}:{updated_at}".encode("utf-8")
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
        if not payment.reference:
            payment.reference = order_id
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
    except IntegrityError:
        db.session.rollback()
        if WebhookEvent.query.filter_by(event_key=event_key).first():
            return jsonify({"received": True, "duplicate": True}), 200
        current_app.logger.exception("Point webhook integrity failure: payment_id=%s", payment.id)
        return jsonify({"error": "No se pudo registrar la notificación Point."}), 500
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Point webhook persistence failed: payment_id=%s", payment.id)
        return jsonify({"error": "No se pudo registrar la notificación Point."}), 500

    return jsonify({"received": True, "status": new_status}), 200
