"""Blueprint de ventas: carrito, checkout, historial y tickets."""

import csv
import base64
import hashlib
import json
import re
import traceback
from decimal import Decimal, InvalidOperation
from datetime import datetime
from io import BytesIO, StringIO

from flask import Blueprint, abort, current_app, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from app import tenant_required, utcnow
from stockarmobile.constants import HEADER_CSRF_TOKEN, SALE_STATUS_CONFIRMED
from services.sales import InventoryService, PricingService, ReceiptService, SaleService, ValidationService
from services.mercadopago_oauth_service import MercadoPagoOAuthService
from services.mercadopago_service import MercadoPagoService
from services.sales_calculation_service import calculate_sale_totals, to_decimal
from services.whatsapp_share_service import build_whatsapp_share_url
from stockarmobile.helpers.money import safe_decimal
from stockarmobile.helpers.numbers import safe_float
from stockarmobile.responses import api_error
import qrcode

bp = Blueprint("sales", __name__)
SALE_PUBLIC_TOKEN_SALT = "sales-public-share-v1"
SALE_PUBLIC_TOKEN_MAX_AGE_SECONDS = 60 * 60 * 24 * 30


def _api_error(message, status=400, **extra):
    return api_error(message, status, **extra)


def _can_issue_arca_pos(user=None):
    """True for tenant admins or employees granted the dedicated ARCA POS permission."""
    from stockarmobile.permissions import parse_permissions_json

    user = user or current_user
    role = str(getattr(user, "role", "") or "").strip().lower()
    return role in {"admin", "superadmin"} or "arca_pos" in parse_permissions_json(
        getattr(user, "permissions_json", None)
    )


def _arca_sale_document_enabled(sale):
    """Check the merchant's explicit A/B/C enablement before showing POS issuance."""
    document_type = str(getattr(sale, "tipo_comprobante", "") or "").strip().lower()
    if document_type not in {"factura_a", "factura_b", "factura_c"}:
        return False
    from app import Company
    from services.business_billing_service import BusinessBillingService

    company = Company.query.filter_by(id=getattr(sale, "company_id", None)).first()
    if company is None:
        return False
    config = BusinessBillingService.load_config(company)
    return bool((config.get("documents_enabled") or {}).get(document_type))


def _api_exception(message, exc: Exception, status=400, **extra):
    # Diagnostics stay server-side; API clients receive only a safe message.
    current_app.logger.exception("%s (%s)", message, exc.__class__.__name__)
    payload = {
        "success": False,
        "exception": exc.__class__.__name__,
        **extra,
    }
    # Force the public error field after merging optional metadata so a lower
    # layer can never accidentally overwrite the safe message.
    payload["error"] = str(message)
    return jsonify(payload), status


def _mp_qr_trace_enter(endpoint_name: str):
    g.mp_qr_endpoint_entered = True
    current_app.logger.info(
        "MP QR trace entered endpoint: method=%s path=%s endpoint=%s csrf_header_present=%s company_id=%s user_id=%s",
        request.method,
        request.path,
        endpoint_name,
        bool(request.headers.get(HEADER_CSRF_TOKEN)),
        getattr(current_user, "company_id", None) if current_user.is_authenticated else None,
        getattr(current_user, "id", None) if current_user.is_authenticated else None,
    )


def _to_float(value, default=0.0):
    return safe_float(value, default)


def _to_decimal(value, default="0.00"):
    return safe_decimal(value, default)


def _is_truthy(value):
    return ValidationService.is_truthy(value)


def _clean_comprobante_type(raw_value):
    return ValidationService.clean_comprobante_type(raw_value)


def _resolve_comprobante_payload(data):
    return ValidationService.resolve_comprobante_payload(data)


def _requires_identified_client(data, requiere_comprobante, tipo_comprobante):
    return ValidationService.requires_identified_client(data, requiere_comprobante, tipo_comprobante)


def _sanitize_checkout_token(raw_value):
    return ValidationService.sanitize_checkout_token(raw_value)


def _new_checkout_token():
    return ValidationService.new_checkout_token()


def _active_cart_branch_scope():
    """Keep operational carts and quote prefills isolated to the selected branch."""
    from stockarmobile.branch_context import get_active_branch_id

    branch_id = get_active_branch_id()
    return int(branch_id) if branch_id is not None else "default"


def _cart_key():
    company_id = getattr(current_user, "company_id", None) or "global"
    return f"cart_{company_id}_{current_user.id}_{_active_cart_branch_scope()}"


def _cart_tenant_key():
    company_id = getattr(current_user, "company_id", None) or "global"
    return f"{company_id}:{current_user.id}"


def _quote_cart_prefill_session_key():
    return f"quote_cart_prefill_{_cart_tenant_key()}_{_active_cart_branch_scope()}"


def _set_quote_cart_prefill(payload):
    if payload is None:
        session.pop(_quote_cart_prefill_session_key(), None)
    else:
        session[_quote_cart_prefill_session_key()] = payload
    session.modified = True


def _pop_quote_cart_prefill():
    payload = session.pop(_quote_cart_prefill_session_key(), None)
    session.modified = True
    return payload


def _get_quote_cart_prefill():
    return session.get(_quote_cart_prefill_session_key())


def _quote_id_from_checkout_token(token):
    raw = (token or "").strip()
    if not raw.startswith("quote-cart-"):
        return None
    suffix = raw[len("quote-cart-"):]
    if not suffix.isdigit():
        return None
    return int(suffix)


def _mark_quote_as_converted_from_checkout_token(checkout_token, sale_id):
    from app import Payment, Quote, Sale, db, scope_query_to_company, utcnow
    from crm_models import CRMOpportunity

    quote_id = _quote_id_from_checkout_token(checkout_token)
    if not quote_id:
        return
    quote = scope_query_to_company(db.session.query(Quote), Quote).filter(Quote.id == quote_id).with_for_update().first()
    if quote is None:
        return
    quote.status = "CONVERTIDO"
    quote.converted_sale_id = sale_id

    # Keep an explicitly linked CRM opportunity in sync with the authoritative
    # quote conversion. A closed/won opportunity must reference the actual sale,
    # not just retain an estimated amount and an unlinked "Ganado" label.
    sale = scope_query_to_company(Sale.query, Sale).filter(Sale.id == sale_id).first()
    if sale is not None:
        opportunities = CRMOpportunity.query.filter_by(
            company_id=quote.company_id,
            quote_id=quote.id,
            client_id=quote.client_id,
        ).all()
        for opportunity in opportunities:
            opportunity.sale_id = sale.id
            opportunity.stage = "ganado"
            opportunity.status = "closed"
            opportunity.value = sale.total_amount
            opportunity.probability = 100
            opportunity.updated_at = utcnow()

    # A manual POS conversion closes the AI checkout locally. Any late Mercado
    # Pago webhook must see the converted quote and must never create a second sale.
    payments = Payment.query.filter(
        Payment.company_id == quote.company_id,
        Payment.provider == "mercadopago_ai_order",
        Payment.external_reference.like(f"flow:ai_order|company_id:{int(quote.company_id)}|quote_id:{int(quote.id)}|%"),
        Payment.status.in_(["pending", "in_process", "authorized"]),
    ).all()
    for payment in payments:
        payment.status = "cancelled"
        payment.reference = f"manual_conversion:sale_id:{int(sale_id)}"


def _current_open_cash_session():
    from app import CashSession, scope_query_to_company

    session_query = scope_query_to_company(CashSession.query.filter_by(status="abierta", user_id=current_user.id), CashSession)
    from stockarmobile.branch_context import get_active_branch_id
    active_branch_id = get_active_branch_id()
    if active_branch_id is not None:
        session_query = session_query.filter(CashSession.branch_id == active_branch_id)
    return session_query.order_by(CashSession.opened_at.desc()).with_for_update().first()


def _require_open_cash_session(json_response=False):
    open_session = _current_open_cash_session()
    if open_session is not None:
        return open_session
    message = "Debes abrir una caja antes de comenzar a vender."
    if json_response:
        return jsonify({"error": message}), 409
    flash(message, "warning")
    return None


def _sale_accessible_query(query, model):
    from app import scope_query_to_company

    scoped_query = scope_query_to_company(query, model)
    if hasattr(model, "branch_id"):
        from stockarmobile.branch_context import get_active_branch_id
        active_branch_id = get_active_branch_id()
        if active_branch_id is not None:
            scoped_query = scoped_query.filter(model.branch_id == active_branch_id)
    if getattr(current_user, "role", None) in {"admin", "superadmin"}:
        return scoped_query
    seller_id = getattr(current_user, "id", None)
    if hasattr(model, "seller_id"):
        return scoped_query.filter(model.seller_id == seller_id)
    return scoped_query


def _sale_ticket_accessible_query(query, model):
    """Admins may reprint historical sales from any branch in their own company."""
    from app import scope_query_to_company

    if getattr(current_user, "role", None) in {"admin", "superadmin"}:
        return scope_query_to_company(query, model)
    return _sale_accessible_query(query, model)


def _pos_qr_draft_session_key():
    """Keep pending POS QR state isolated by tenant, user, and active branch."""
    return f"pos_qr_draft_{_cart_tenant_key()}_{_active_cart_branch_scope()}"


def _pos_qr_snapshot(items, payload, *, total_amount, currency, branch_id=None, cash_session_id=None):
    normalized_items = []
    requiere_comprobante, tipo_comprobante, observacion_comprobante = _resolve_comprobante_payload(payload)
    for item in items:
        normalized_items.append(
            {
                "productId": int(item.get("productId") or item.get("product_id") or 0),
                "name": item.get("name") or "",
                "price": float(item.get("price") or 0),
                "quantity": float(item.get("quantity") or 0),
                "discount": float(item.get("discount") or 0),
                "price_source": str(item.get("price_source") or "minorista"),
                "price_list_id": int(item.get("price_list_id")) if item.get("price_list_id") not in (None, "") else None,
                "wholesale_discount_percent": float(item.get("wholesale_discount_percent")) if item.get("wholesale_discount_percent") not in (None, "") else None,
                "wholesale_reference_price": float(item.get("wholesale_reference_price")) if item.get("wholesale_reference_price") not in (None, "") else None,
                "barcode": item.get("barcode") or "",
            }
        )
    cart_hash = hashlib.sha256(json.dumps(normalized_items, sort_keys=True).encode("utf-8")).hexdigest()
    return {
        "items": normalized_items,
        "client_id": payload.get("client_id") or payload.get("cliente_id") or "",
        "checkout_token": payload.get("checkout_token") or payload.get("checkoutToken") or "",
        "quote_id": payload.get("quote_id") or payload.get("quoteId") or "",
        "note": payload.get("note") or "",
        "document_type": payload.get("document_type") or payload.get("tipo_comprobante") or "venta",
        "requiere_comprobante": requiere_comprobante,
        "tipo_comprobante": tipo_comprobante,
        "observacion_comprobante": observacion_comprobante,
        "descuento_general": float(payload.get("descuento_general") or payload.get("general_discount") or 0),
        "recargo": float(payload.get("recargo") or payload.get("surcharge") or 0),
        "discount_type": payload.get("discount_type"),
        "discount_value": payload.get("discount_value"),
        "discount_reason": payload.get("discount_reason"),
        "discount_applied_amount": payload.get("discount_applied_amount"),
        "surcharge_type": payload.get("surcharge_type"),
        "surcharge_value": payload.get("surcharge_value"),
        "surcharge_reason": payload.get("surcharge_reason"),
        "surcharge_applied_amount": payload.get("surcharge_applied_amount"),
        "tax_amount": float(payload.get("tax_amount") if payload.get("tax_amount") not in (None, "") else (payload.get("tax") or 0)),
        "charges_json": payload.get("charges_json"),
        "total_amount": float(total_amount),
        "currency": currency,
        "branch_id": int(branch_id) if branch_id not in (None, "") else None,
        "cash_session_id": int(cash_session_id) if cash_session_id not in (None, "") else None,
        "cart_hash": cart_hash,
    }


def _pos_qr_branch_context_error(snapshot, *, company_id, active_branch_id, cash_session_branch_id):
    """Reject finalizing a paid POS QR under a branch other than its origin."""
    from app import Branch

    raw_branch_id = (snapshot or {}).get("branch_id")
    expected_branch_id = None
    if raw_branch_id not in (None, ""):
        try:
            expected_branch_id = int(raw_branch_id)
        except (TypeError, ValueError):
            return "El cobro QR tiene una sucursal de origen inválida. No se generó la venta."

    if expected_branch_id is None:
        active_branches = (
            Branch.query.filter_by(company_id=int(company_id), active=True)
            .order_by(Branch.id.asc())
            .all()
        )
        if len(active_branches) > 1:
            return (
                "Este QR fue generado antes de guardar su sucursal de origen. "
                "Por seguridad, no se puede confirmar automáticamente en una empresa multisucursal. "
                "Solicitá la revisión del pago antes de generar otro cobro."
            )
        if len(active_branches) == 1:
            expected_branch_id = int(active_branches[0].id)
        else:
            return None

    origin_branch = Branch.query.filter_by(
        id=expected_branch_id,
        company_id=int(company_id),
        active=True,
    ).first()
    if origin_branch is None:
        return "La sucursal donde se generó el QR ya no está activa. Revisá el pago antes de confirmar la venta."

    for raw_current_branch_id in (active_branch_id, cash_session_branch_id):
        if raw_current_branch_id in (None, ""):
            continue
        try:
            current_branch_id = int(raw_current_branch_id)
        except (TypeError, ValueError):
            return "No se pudo validar la sucursal de la caja abierta."
        if current_branch_id != expected_branch_id:
            return (
                f"Este cobro QR pertenece a {origin_branch.name}. "
                "Cambiá a esa sucursal para finalizar la venta; no se modificó el stock de otra sucursal."
            )
    return None


def _qr_data_uri(content: str) -> str:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(content)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _get_pos_qr_draft():
    return session.get(_pos_qr_draft_session_key())


def _set_pos_qr_draft(value):
    if value is None:
        session.pop(_pos_qr_draft_session_key(), None)
    else:
        session[_pos_qr_draft_session_key()] = value
    session.modified = True


def _pos_qr_journal_conflict(operation, payment):
    """Return a safe conflict message when local QR state disagrees with the durable journal."""
    import app as stock_app

    try:
        journal = stock_app.critical_journal_store.get(
            operation_type="pos_qr",
            request_key=operation.request_key,
            company_id=int(operation.company_id),
        )
    except Exception:
        current_app.logger.exception("No se pudo consultar el journal QR para reproducir un resultado.")
        return "No se pudo verificar el journal QR. No se generará otra operación."

    if journal is None:
        return None
    if (
        int(journal.get("user_id") or 0) != int(operation.user_id)
        or int(journal.get("branch_id") or 0) != int(operation.branch_id)
        or str(journal.get("payload_hash") or "") != str(operation.payload_hash)
        or str(journal.get("external_reference") or "") != str(operation.external_reference)
        or int(journal.get("local_record_id") or 0) != int(operation.payment_id)
    ):
        return "El journal QR no coincide con el registro local. Requiere conciliación manual."

    journal_state = str(journal.get("state") or "")
    external_created = bool(journal.get("external_created"))
    journal_external_id = str(journal.get("external_id") or "")
    local_external_id = str(payment.preference_id or "")

    if journal_state in {"blocked", "restored"}:
        return "La operación QR está bloqueada en el journal y requiere conciliación manual."
    if external_created and (
        journal_state != "confirmed"
        or not journal_external_id
        or local_external_id != journal_external_id
        or operation.state != "confirmed"
        or not operation.response_json
    ):
        return "El journal registra una creación externa que no coincide con el estado local. No se repetirá."
    if journal_state == "confirmed" and (
        not external_created
        or not journal_external_id
        or local_external_id != journal_external_id
        or operation.state != "confirmed"
        or not operation.response_json
    ):
        return "El journal confirma una operación que no coincide con el estado local. Requiere conciliación manual."
    if operation.state == "confirmed" and journal_state != "confirmed":
        return "El registro local confirma un QR que el journal no confirma. Requiere conciliación manual."
    return None


def _pos_qr_request_result(operation, company_id, user_id, branch_id, payload_hash):
    from app import Payment

    if (
        operation.company_id != company_id
        or operation.user_id != user_id
        or operation.branch_id != branch_id
        or operation.payload_hash != payload_hash
    ):
        return _api_error("La clave QR corresponde a otro contenido o identidad.", status=409)
    payment = Payment.query.filter_by(
        id=operation.payment_id, company_id=company_id, user_id=user_id,
        external_reference=operation.external_reference, provider="mercadopago_pos",
    ).first()
    if payment is None:
        return _api_error("El registro QR no coincide con el pago. Requiere revisión manual.", status=409)
    if not _pos_qr_payment_matches(operation, payment):
        return _api_error("El contenido del pago QR no coincide. Requiere revisión manual.", status=409)
    journal_conflict = _pos_qr_journal_conflict(operation, payment)
    if journal_conflict:
        return _api_error(journal_conflict, status=409, code="pos_qr_journal_conflict")
    if operation.state == "confirmed" and operation.response_json:
        try:
            result = json.loads(operation.response_json)
        except (TypeError, ValueError):
            return _api_error("El resultado QR no es válido. Requiere revisión manual.", status=409)
        if (
            not isinstance(result, dict)
            or result.get("payment_id") != payment.id
            or not payment.preference_id
            or result.get("preference_id") != payment.preference_id
        ):
            return _api_error("El resultado QR no coincide con el pago. Requiere revisión manual.", status=409)
        _sync_pos_qr_critical_journal(
            operation,
            state="confirmed",
            external_id=payment.preference_id,
            external_created=True,
            audit_event="confirmed_result_replayed",
        )
        from app import db
        db.session.commit()
        return jsonify(result)
    _sync_pos_qr_critical_journal(
        operation,
        state="uncertain",
        external_created=False,
        audit_event="uncertain_result_replayed",
    )
    from app import db
    db.session.commit()
    return _api_error(
        "Cobro QR en verificación. No generes otro; consultá su resultado.",
        status=409, code="pos_qr_verification_required",
    )


def _sync_pos_qr_critical_journal(operation, *, state, external_id=None, external_created=None, audit_event=None):
    import app as stock_app
    store = stock_app.critical_journal_store
    if stock_app.app.config.get("IS_PRODUCTION_ENV") and not store.is_independent:
        from services.critical_operation_journal_store import CriticalJournalUnavailable
        raise CriticalJournalUnavailable(
            "Journal independiente no disponible. Operación crítica bloqueada."
        )

    existing = store.get(
        operation_type="pos_qr",
        request_key=operation.request_key,
        company_id=int(operation.company_id),
    )
    if existing is not None:
        if (
            int(existing.get("user_id") or 0) != int(operation.user_id)
            or int(existing.get("branch_id") or 0) != int(operation.branch_id)
            or str(existing.get("payload_hash") or "") != str(operation.payload_hash)
            or str(existing.get("external_reference") or "") != str(operation.external_reference)
            or int(existing.get("local_record_id") or 0) != int(operation.payment_id)
        ):
            from services.critical_operation_journal_store import CriticalJournalUnavailable
            raise CriticalJournalUnavailable(
                "La clave QR ya está asociada a otro contenido o registro durable."
            )
        existing_state = str(existing.get("state") or "")
        existing_external_id = str(existing.get("external_id") or "")
        if existing_state in {"blocked", "restored"}:
            from services.critical_operation_journal_store import CriticalJournalUnavailable
            raise CriticalJournalUnavailable("La operación QR requiere conciliación manual.")
        if existing_state == "confirmed" and (
            state != "confirmed"
            or not external_created
            or not external_id
            or str(external_id) != existing_external_id
        ):
            from services.critical_operation_journal_store import CriticalJournalUnavailable
            raise CriticalJournalUnavailable("No se permite degradar ni reemplazar una confirmación QR.")
        if bool(existing.get("external_created")) and not external_created:
            from services.critical_operation_journal_store import CriticalJournalUnavailable
            raise CriticalJournalUnavailable("El journal registra una creación externa; no se permite reabrirla.")
        if state == "processing" and existing_state != "processing":
            from services.critical_operation_journal_store import CriticalJournalUnavailable
            raise CriticalJournalUnavailable("No se permite reiniciar una operación QR existente.")

    store.reserve(
        operation_type="pos_qr",
        request_key=operation.request_key,
        company_id=int(operation.company_id),
        user_id=int(operation.user_id),
        branch_id=int(operation.branch_id),
        payload_hash=operation.payload_hash,
        external_reference=operation.external_reference,
        external_id=external_id,
        local_record_id=operation.payment_id,
        state=state,
        external_call_count=1,
        external_created=bool(external_created),
        payload_json=operation.expected_json,
        audit_event=audit_event or state,
    )
    store.update(
        operation_type="pos_qr",
        request_key=operation.request_key,
        company_id=int(operation.company_id),
        state=state,
        external_reference=operation.external_reference,
        external_id=external_id,
        local_record_id=operation.payment_id,
        external_call_count=1,
        external_created=bool(external_created),
        payload_json=operation.expected_json,
        audit_event=audit_event or state,
    )


def _pos_qr_payment_matches(operation, payment):
    try:
        expected = json.loads(operation.expected_json)
        snapshot = json.loads(payment.payload_json)["snapshot"]
        snapshot_hash = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return (
            snapshot_hash == expected["snapshot_hash"]
            and Decimal(str(payment.amount)) == Decimal(expected["amount"])
            and payment.currency == expected["currency"]
            and snapshot["branch_id"] == operation.branch_id
        )
    except (TypeError, ValueError, KeyError, InvalidOperation):
        return False


def _pos_qr_verified_preference(preference, operation, payment):
    expected = json.loads(operation.expected_json)
    items = preference.get("items")
    metadata = preference.get("metadata")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(metadata, dict):
        return False
    item = items[0]
    if not isinstance(item, dict):
        return False
    try:
        amount_matches = Decimal(str(item.get("unit_price"))) == Decimal(str(payment.amount))
        quantity_matches = Decimal(str(item.get("quantity"))) == 1
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (
        str(preference.get("id") or "") != ""
        and str(preference.get("collector_id") or "") == operation.collector_id
        and preference.get("external_reference") == operation.external_reference
        and item.get("id") == operation.external_reference
        and item.get("title") == expected["title"]
        and item.get("description") == "Cobro QR Mercado Pago desde POS"
        and item.get("currency_id") == payment.currency
        and amount_matches and quantity_matches
        and all(str(metadata.get(key) or "") == str(value or "") for key, value in expected["metadata"].items())
    )


@bp.post("/api/mp-qr/verify")
@tenant_required
def api_mp_qr_verify():
    from app import Payment, PosQrCreationRequest, db
    from stockarmobile.branch_context import get_active_branch_id

    if (request.headers.get("X-Cart-Tenant") or "").strip() != _cart_tenant_key():
        return _api_error("Carrito fuera de contexto de empresa o usuario.", status=409)
    key = str((request.get_json(silent=True) or {}).get("request_key") or "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
        return _api_error("Identificador QR inválido.", status=400)
    branch_id = get_active_branch_id()
    operation = PosQrCreationRequest.query.filter_by(
        request_key=key, company_id=current_user.company_id, user_id=current_user.id,
        branch_id=branch_id,
    ).first()
    if operation is None:
        return _api_error("No se encontró el cobro. Su ausencia no confirma que no exista externamente; requiere revisión.", status=409)
    payment = Payment.query.filter_by(
        id=operation.payment_id, company_id=operation.company_id, user_id=operation.user_id,
        external_reference=operation.external_reference, provider="mercadopago_pos",
    ).first()
    if payment is None:
        return _api_error("El pago local no coincide. Requiere revisión manual.", status=409)
    if not _pos_qr_payment_matches(operation, payment):
        return _api_error("El contenido del pago QR no coincide. Requiere revisión manual.", status=409)
    if operation.state == "confirmed" and operation.response_json:
        return _pos_qr_request_result(operation, operation.company_id, operation.user_id, operation.branch_id, operation.payload_hash)
    try:
        oauth = MercadoPagoOAuthService()
        connection = oauth.get_connection(company_id=operation.company_id)
        if str(getattr(connection, "mp_user_id", "") or "") != operation.collector_id:
            return _api_error("La cuenta de Mercado Pago cambió. Requiere revisión manual.", status=409)
        token = oauth.ensure_access_token(company_id=operation.company_id)
        service = MercadoPagoService()
        search = service.search_pos_checkout_preferences(
            external_reference=operation.external_reference, access_token=token,
        )
        elements = search.get("elements")
        if search.get("total") != 1 or not isinstance(elements, list) or len(elements) != 1:
            return _api_error("Resultado QR no concluyente. Requiere revisión manual.", status=409,
                              code="pos_qr_verification_required")
        found = elements[0]
        if not isinstance(found, dict) or found.get("external_reference") != operation.external_reference or not found.get("id"):
            return _api_error("La preferencia encontrada no coincide. Requiere revisión manual.", status=409)
        preference = service.get_pos_checkout_preference(preference_id=str(found["id"]), access_token=token)
        if str(preference.get("id") or "") != str(found["id"]) or not _pos_qr_verified_preference(preference, operation, payment):
            return _api_error("La preferencia encontrada no coincide. Requiere revisión manual.", status=409)
        checkout_url = preference.get("init_point") or preference.get("sandbox_init_point") or ""
        if not checkout_url:
            return _api_error("La preferencia no contiene una URL verificable.", status=409)
        operation = PosQrCreationRequest.query.filter_by(id=operation.id).with_for_update().populate_existing().one()
        db.session.refresh(payment)
        if operation.state == "confirmed":
            if payment.preference_id != str(preference["id"]):
                return _api_error("Preferencias QR inconsistentes. Requiere revisión manual.", status=409)
            return _pos_qr_request_result(operation, operation.company_id, operation.user_id, operation.branch_id, operation.payload_hash)
        payment.preference_id = str(preference["id"])
        payment.reference = f"pos_draft:{payment.id}"
        result = {
            "success": True, "status": "recovered", "payment_id": payment.id,
            "preference_id": payment.preference_id,
            "status_url": url_for("sales.api_mp_qr_status", draft_id=payment.id),
            "finalize_url": url_for("sales.api_mp_qr_finalize", draft_id=payment.id),
            "checkout_url": checkout_url, "qr_data_uri": _qr_data_uri(checkout_url),
            "total": float(payment.amount), "currency": payment.currency,
            "status_label": "Pendiente de aprobación",
        }
        operation.state = "confirmed"
        operation.response_json = json.dumps(result, ensure_ascii=False)
        _sync_pos_qr_critical_journal(
            operation,
            state="confirmed",
            external_id=preference["id"],
            external_created=True,
            audit_event="external_preference_reconciled",
        )
        db.session.commit()
        return jsonify(result)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo verificar la preferencia QR existente.")
        return _api_error("No se pudo verificar el cobro. No generes otro; requiere revisión.", status=503)


def _extract_pos_ids_from_debug_response(debug_payload):
    if not isinstance(debug_payload, dict):
        return []
    response = debug_payload.get("response")
    rows = []
    if isinstance(response, dict):
        maybe_rows = response.get("results")
        if isinstance(maybe_rows, list):
            rows = maybe_rows
    elif isinstance(response, list):
        rows = response

    pos_ids = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pos_id = str(row.get("id") or "").strip()
        if pos_id:
            pos_ids.append(pos_id)
    return pos_ids


def _get_cart():
    cart = session.get(_cart_key(), {"items": {}})
    cart.setdefault("items", {})
    return cart


def _save_cart(cart):
    session[_cart_key()] = cart
    session.modified = True


def _branch_available_stock(product):
    from stockarmobile.branch_context import get_active_branch_id
    from stockarmobile.branch_inventory import available_stock
    branch_id = get_active_branch_id()
    return available_stock(product, branch_id) if branch_id is not None else float(product.stock or 0)


def _calculate_lines(items, *, lock_for_update=False, discount_overrides=None, branch_id=None):
    if branch_id is None:
        from stockarmobile.branch_context import get_active_branch_id
        branch_id = get_active_branch_id()
    from app import Product, db, scope_query_to_company

    product_ids = sorted(int(prod_id) for prod_id in items.keys())

    def _fetch_products(candidate_ids):
        product_query = scope_query_to_company(db.session.query(Product), Product).filter(Product.id.in_(candidate_ids), Product.active.is_(True)).order_by(Product.id.asc())
        if lock_for_update:
            product_query = product_query.with_for_update().populate_existing()
        products = {product.id: product for product in product_query.all()}
        current_app.logger.info("[sales] productos recibidos para calcular lineas: product_ids=%s encontrados=%s", candidate_ids, len(products))
        return products

    return InventoryService.calculate_lines(
        items=items,
        current_user=current_user,
        fetch_products_func=_fetch_products,
        discount_overrides=discount_overrides,
        branch_id=branch_id,
    )


def _sale_snapshot(sale, items=None):
    source_items = items if items is not None else sale.items
    return {
        "sale": {
            "id": sale.id,
            "customer": sale.customer,
            "subtotal": float(sale.subtotal or 0),
            "discount": float(sale.discount or 0),
            "tax": float(sale.tax or 0),
            "total_amount": float(sale.total_amount or 0),
            "payment_method": sale.payment_method,
            "secondary_payment_method": sale.secondary_payment_method,
            "paid_amount": float(sale.paid_amount or 0),
            "secondary_paid_amount": float(sale.secondary_paid_amount or 0),
            "charges_json": getattr(sale, "charges_json", None),
            "note": sale.note,
            "status": sale.status,
        },
        "items": [
            {
                "product_id": item.product_id,
                "product_name": item.product.name if item.product else getattr(item, "product_name", None),
                "unit_measure": item.product.unit_measure if item.product else getattr(item, "unit_measure", None),
                "quantity": float(item.quantity or 0),
                "price": float(item.price or 0),
                "discount": float(item.discount or 0),
                "total_amount": float(getattr(item, "total_amount", 0) or 0),
            }
            for item in source_items
        ],
    }


def _json_dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


@bp.route("/")
@tenant_required
def index():
    from app import BranchStock, Client, Company, FiscalDocument, Product, Sale, db, scope_query_to_company

    from stockarmobile.branch_context import get_active_branch_id
    branch_id = get_active_branch_id()
    low_stock = request.args.get("low_stock")
    search = request.args.get("q") or request.args.get("search")
    category = request.args.get("category") or request.args.get("categoria")
    products_query = scope_query_to_company(Product.query.filter_by(active=True), Product)
    if branch_id is not None:
        products_query = products_query.outerjoin(
            BranchStock,
            (BranchStock.product_id == Product.id)
            & (BranchStock.company_id == Product.company_id)
            & (BranchStock.branch_id == branch_id),
        )
    if search:
        like = f"%{search}%"
        products_query = products_query.filter((Product.name.ilike(like)) | (Product.barcode.ilike(like)) | (Product.category.ilike(like)))
    if category:
        products_query = products_query.filter(Product.category == category)
    if low_stock:
        if branch_id is not None:
            products_query = products_query.filter(
                db.func.coalesce(BranchStock.stock, 0)
                <= db.func.coalesce(BranchStock.min_stock, Product.min_stock)
            )
        else:
            products_query = products_query.filter(Product.stock <= Product.min_stock)
    products = products_query.order_by(Product.favorite.desc(), Product.name).all()
    for product in products:
        if branch_id is not None:
            from stockarmobile.branch_inventory import available_stock
            product.branch_stock_display = available_stock(product, branch_id)
        else:
            product.branch_stock_display = float(product.stock or 0)
    categories = [c[0] for c in scope_query_to_company(Product.query.with_entities(Product.category), Product).filter(Product.active.is_(True)).distinct().order_by(Product.category).all() if c[0]]
    clients = scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all()
    quick_price_lists = []
    can_assign_wholesale_client = getattr(current_user, "role", None) == "admin"
    if can_assign_wholesale_client:
        try:
            from wholesale_pricing import active_price_lists
            quick_price_lists = active_price_lists(getattr(current_user, "company_id", None))
        except Exception:
            current_app.logger.exception("Could not load wholesale lists for POS quick client creation")
            quick_price_lists = []
    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first()
    has_qr_data = bool(
        company
        and (
            company.payment_alias
            or company.payment_cbu
            or company.payment_cvu
            or company.payment_qr_text
            or company.payment_qr_url
        )
    )
    qr_payment_image_url = None
    if has_qr_data:
        qr_payment_image_url = url_for(
            "qr_labels.payment_qr",
            alias=company.payment_alias or "",
            cbu=company.payment_cbu or "",
            cvu=company.payment_cvu or "",
            text=company.payment_qr_text or company.name or "",
            url=company.payment_qr_url or "",
        )
    mp_connection_summary = MercadoPagoOAuthService().summarize_connection(getattr(company, "mercadopago_connection", None)) if company else MercadoPagoOAuthService().summarize_connection(None)
    cash_session_open = _current_open_cash_session() is not None
    current_cash_session = _current_open_cash_session()
    quote_cart_prefill = _pop_quote_cart_prefill()
    total_sales_amount = _sale_accessible_query(db.session.query(db.func.coalesce(db.func.sum(Sale.total_amount), 0)), Sale).scalar() or 0
    sales = _sale_accessible_query(Sale.query.options(selectinload(Sale.client)), Sale).order_by(Sale.date.desc()).limit(20).all()
    sale_ids = [int(sale.id) for sale in sales]
    sale_fiscal_status_by_id = {}
    if sale_ids and company is not None:
        fiscal_rows = FiscalDocument.query.filter(
            FiscalDocument.company_id == company.id,
            FiscalDocument.source_type == "sale",
            FiscalDocument.source_id.in_(sale_ids),
        ).order_by(FiscalDocument.id.asc()).all()
        for fiscal_row in fiscal_rows:
            # Keep the latest fiscal attempt for each sale. A commercial
            # legacy flag alone is never treated as proof of CAE authorization.
            sale_fiscal_status_by_id[int(fiscal_row.source_id)] = fiscal_row
    from services.business_billing_service import BusinessBillingService
    billing_config = BusinessBillingService.load_config(company) if company else {}
    can_use_arca_pos = _can_issue_arca_pos()
    billing_documents_enabled = (
        billing_config.get("documents_enabled") or {}
        if can_use_arca_pos else {}
    )
    company_preferences = {}
    try:
        company_preferences = json.loads(getattr(company, "preferences_json", None) or "{}") if company else {}
    except Exception:
        company_preferences = {}
    from stockarmobile.branch_context import get_active_branch
    selected_physical_branch = get_active_branch()
    active_branch = (
        selected_physical_branch.name
        if selected_physical_branch is not None
        else "Casa central"
    )
    return render_template(
        "ventas/index.html",
        products=products,
        categorias=categories,
        clientes=clients,
        quick_price_lists=quick_price_lists,
        can_assign_wholesale_client=can_assign_wholesale_client,
        sales=sales,
        sale_fiscal_status_by_id=sale_fiscal_status_by_id,
        total_sales=total_sales_amount,
        company_name=(company.name if company else "Mi comercio"),
        qr_payment_image_url=qr_payment_image_url,
        has_qr_payment_data=has_qr_data,
        mp_connection_summary=mp_connection_summary,
        cash_session_open=cash_session_open,
        current_cash_session=current_cash_session,
        pos_qr_branch_id=getattr(current_cash_session, "branch_id", None) or branch_id,
        active_branch=active_branch,
        pos_user_name=getattr(current_user, "username", ""),
        quote_cart_prefill=quote_cart_prefill,
        billing_documents_enabled=billing_documents_enabled,
        can_issue_arca_pos=can_use_arca_pos,
    )


@bp.route("/api/pos/search")
@tenant_required
def api_pos_search_products():
    from app import Product, scope_query_to_company

    term = (request.args.get("q") or "").strip()
    limit = min(max(int(request.args.get("limit", 12) or 12), 1), 30)
    query = scope_query_to_company(Product.query.filter(Product.active.is_(True)), Product)

    if term:
        like = f"%{term}%"
        query = query.filter(
            (Product.name.ilike(like))
            | (Product.barcode.ilike(like))
            | (Product.brand.ilike(like))
            | (Product.category.ilike(like))
            | (Product.description.ilike(like))
        )

    products = query.order_by(Product.favorite.desc(), Product.name.asc()).limit(limit).all()
    rows = [
        {
            "id": product.id,
            "name": product.name,
            "barcode": product.barcode,
            "brand": product.brand or "",
            "category": product.category or "",
            "description": product.description or "",
            "price": float(product.price or 0),
            "stock": _branch_available_stock(product),
            "min_stock": float(product.min_stock or 0),
            "favorite": bool(product.favorite),
            "discount": float(product.discount or 0),
            "unit_measure": product.unit_measure or "u",
            "photo": product.photo or "",
        }
        for product in products
    ]
    return jsonify({"query": term, "count": len(rows), "products": rows})


@bp.route("/api/pos/hints")
@tenant_required
def api_pos_hints():
    from app import Product, Sale, SaleItem, db, scope_query_to_company

    company_id = getattr(current_user, "company_id", None)
    if company_id is None:
        return jsonify({"recent": [], "top": []})

    from stockarmobile.branch_context import get_active_branch_id
    active_branch_id = get_active_branch_id()
    recent_query = scope_query_to_company(
        db.session.query(SaleItem.product_id, Sale.date)
        .join(Sale, SaleItem.sale_id == Sale.id)
        .filter(SaleItem.product_id.isnot(None)),
        Sale,
    )
    if active_branch_id is not None:
        recent_query = recent_query.filter(Sale.branch_id == active_branch_id)
    recent_rows = recent_query.order_by(Sale.date.desc(), Sale.id.desc()).limit(120).all()
    recent_ids = []
    seen_recent = set()
    for row in recent_rows:
        product_id = int(getattr(row, "product_id", 0) or 0)
        if product_id <= 0 or product_id in seen_recent:
            continue
        seen_recent.add(product_id)
        recent_ids.append(product_id)
        if len(recent_ids) >= 10:
            break

    top_rows = (
        db.session.query(SaleItem.product_id, db.func.coalesce(db.func.sum(SaleItem.quantity), 0).label("qty"))
        .join(Sale, SaleItem.sale_id == Sale.id)
        .filter(Sale.company_id == company_id, SaleItem.product_id.isnot(None))
        .filter(Sale.branch_id == active_branch_id if active_branch_id is not None else True)
        .group_by(SaleItem.product_id)
        .order_by(db.func.coalesce(db.func.sum(SaleItem.quantity), 0).desc())
        .limit(12)
        .all()
    )
    top_ids = [int(getattr(row, "product_id", 0) or 0) for row in top_rows if int(getattr(row, "product_id", 0) or 0) > 0]

    product_ids = list(dict.fromkeys(recent_ids + top_ids))
    products = []
    if product_ids:
        products = (
            scope_query_to_company(Product.query.filter(Product.id.in_(product_ids), Product.active.is_(True)), Product)
            .order_by(Product.name.asc())
            .all()
        )
    by_id = {product.id: product for product in products}

    def _serialize(product):
        return {
            "id": product.id,
            "name": product.name,
            "barcode": product.barcode,
            "brand": product.brand or "",
            "category": product.category or "",
            "price": float(product.price or 0),
            "stock": _branch_available_stock(product),
            "min_stock": float(product.min_stock or 0),
            "favorite": bool(product.favorite),
            "discount": float(product.discount or 0),
            "unit_measure": product.unit_measure or "u",
            "photo": product.photo or "",
        }

    recent = [_serialize(by_id[pid]) for pid in recent_ids if pid in by_id]
    top = [_serialize(by_id[pid]) for pid in top_ids if pid in by_id]
    return jsonify({"recent": recent, "top": top})


@bp.route("/nueva-venta")
@tenant_required
def new_sale():
    from app import Company, Product, db, scope_query_to_company

    products_query = scope_query_to_company(Product.query.filter_by(active=True), Product)
    search = request.args.get("q") or request.args.get("search")
    if search:
        like = f"%{search}%"
        products_query = products_query.filter((Product.name.ilike(like)) | (Product.barcode.ilike(like)) | (Product.category.ilike(like)))
    products = products_query.order_by(Product.name).all()
    for product in products:
        product.branch_stock_display = _branch_available_stock(product)
    cart = _get_cart()
    cart_items = []
    product_ids = [int(prod_id) for prod_id in cart["items"].keys()]
    products_by_id = {}
    if product_ids:
        products_by_id = {p.id: p for p in scope_query_to_company(db.session.query(Product), Product).filter(Product.id.in_(product_ids), Product.active.is_(True)).all()}
    for prod_id, qty in cart["items"].items():
        product = products_by_id.get(int(prod_id))
        if product:
            product.branch_stock_display = _branch_available_stock(product)
            cart_items.append({"product": product, "qty": qty})
    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first()
    return render_template(
        "ventas/new.html",
        products=products,
        cart=cart_items,
        checkout_url=url_for("sales.checkout"),
        company_name=(company.name if company else "Mi comercio"),
    )


@bp.route("/carrito")
@tenant_required
def view_cart():
    return redirect(url_for("sales.checkout"))


@bp.route("/carrito/<int:product_id>", methods=["POST"])
@tenant_required
def add_to_cart(product_id):
    from app import Product, scope_query_to_company

    product = scope_query_to_company(Product.query.filter_by(id=product_id, active=True), Product).first_or_404()
    if not product.active:
        flash("No se pueden vender productos desactivados.", "warning")
        return redirect(url_for("sales.new_sale"))
    qty = _to_float(request.form.get("qty"), 1)
    if qty <= 0:
        flash("La cantidad debe ser mayor a cero.", "danger")
        return redirect(url_for("sales.new_sale"))
    from stockarmobile.branch_context import get_active_branch_id
    from stockarmobile.branch_inventory import available_stock
    branch_id = get_active_branch_id()
    available = available_stock(product, branch_id) if branch_id is not None else float(product.stock or 0)
    if available < qty:
        flash(f"Stock insuficiente para {product.name}. Disponible: {available:g}.", "danger")
        return redirect(url_for("sales.new_sale"))
    cart = _get_cart()
    current_qty = _to_float(cart["items"].get(str(product_id), 0))
    cart["items"][str(product_id)] = min(current_qty + qty, available)
    _save_cart(cart)
    flash(f"{product.name} agregado al carrito.", "success")
    return redirect(request.referrer or url_for("sales.new_sale"))


@bp.route("/checkout", methods=["GET", "POST"])
@tenant_required
def checkout():
    from app import Client, scope_query_to_company

    if request.method == "POST":
        if _require_open_cash_session() is None:
            return redirect(url_for("cash.index"))
        return _create_sale_from_items(_get_cart().get("items", {}), request.form)

    if _require_open_cash_session() is None:
        return redirect(url_for("cash.index"))

    cart = _get_cart()
    if not cart.get("items"):
        flash("Carrito vacio.", "warning")
        return redirect(url_for("sales.new_sale"))
    selected_client_id = request.args.get("client_id", type=int)
    selected_client = None
    if selected_client_id:
        selected_client = scope_query_to_company(
            Client.query.filter_by(id=selected_client_id, active=True), Client
        ).first()
        if selected_client is None:
            flash("El cliente seleccionado no pertenece a tu empresa.", "danger")
            return redirect(url_for("sales.checkout"))
    try:
        products = _calculate_lines(cart["items"])
        if selected_client is not None:
            from services.wholesale_pricing_service import apply_wholesale_prices
            products = apply_wholesale_prices(
                products,
                company_id=getattr(current_user, "company_id", None),
                client=selected_client,
            )
        sale_totals = calculate_sale_totals(
            [{"price": line["price"], "quantity": line["quantity"], "line_discount": line["discount"]} for line in products]
        )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("sales.new_sale"))
    return render_template(
        "ventas/checkout.html",
        products=products,
        clientes=scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all(),
        subtotal=sale_totals["subtotal"],
        discount=sale_totals["line_discount_total"],
        tax_total=sale_totals["tax"],
        total=sale_totals["total"],
        checkout_token=_new_checkout_token(),
        checkout_url=url_for("sales.checkout"),
        selected_client_id=selected_client_id,
    )



@bp.route("/api/cart-pricing", methods=["POST"])
@tenant_required
def api_cart_pricing():
    """Return server-resolved prices for the current POS cart and selected client."""
    from app import Client, db, scope_query_to_company

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "Los datos del carrito no son válidos."}), 400
    incoming_tenant = (request.headers.get("X-Cart-Tenant") or "").strip()
    if incoming_tenant != _cart_tenant_key():
        return jsonify({"error": "Carrito fuera de contexto de empresa o usuario."}), 409

    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 250:
        return jsonify({"error": "El carrito debe contener entre 1 y 250 productos."}), 400
    items = {}
    try:
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise ValueError("Cada producto del carrito debe ser válido.")
            product_id = int(raw.get("productId") or raw.get("product_id") or 0)
            quantity = _to_float(raw.get("quantity") or 0)
            if product_id <= 0 or not quantity or quantity <= 0:
                raise ValueError("El producto o la cantidad del carrito no son válidos.")
            if str(product_id) in items:
                raise ValueError("El carrito contiene productos duplicados.")
            items[str(product_id)] = quantity
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc) or "Datos de carrito inválidos."}), 400

    client_id = payload.get("client_id")
    client = None
    if client_id not in (None, ""):
        try:
            parsed_client_id = int(client_id)
        except (TypeError, ValueError):
            return jsonify({"error": "El cliente seleccionado no es válido."}), 400
        client = (
            scope_query_to_company(Client.query.filter_by(active=True), Client)
            .filter(Client.id == parsed_client_id)
            .first()
        )
        if client is None:
            return jsonify({"error": "El cliente seleccionado no pertenece a tu empresa o está inactivo."}), 400

    client_price_list_name = None
    try:
        lines = _calculate_lines(items)
        from services.wholesale_pricing_service import apply_wholesale_prices
        lines = apply_wholesale_prices(
            lines,
            company_id=int(getattr(current_user, "company_id", 0) or 0),
            client=client,
        )
        if client is not None and getattr(client, "price_list_id", None):
            from wholesale_pricing import PriceList
            client_price_list = PriceList.query.filter_by(
                id=client.price_list_id,
                company_id=getattr(current_user, "company_id", None),
            ).first()
            if client_price_list is not None:
                client_price_list_name = str(client_price_list.name or "")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("POS cart pricing failed for company_id=%s", getattr(current_user, "company_id", None))
        return jsonify({"error": "No se pudieron actualizar los precios del carrito. Revisá la conexión e intentá de nuevo."}), 500

    result = []
    for line in lines:
        product = line.get("product")
        if product is None:
            continue
        price = _to_decimal(line.get("price"))
        quantity = _to_decimal(line.get("quantity"))
        source = str(line.get("price_source") or "minorista")
        percent = line.get("wholesale_discount_percent")
        reference_price = line.get("wholesale_reference_price")
        saving = Decimal("0.00")
        if source == "mayorista" and percent is not None and reference_price is not None:
            saving = max(
                (_to_decimal(reference_price) - price) * quantity,
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
        result.append({
            "product_id": int(product.id),
            "name": str(product.name or ""),
            "quantity": float(quantity),
            "retail_price": float(_to_decimal(getattr(product, "price", 0))),
            "unit_price": float(price),
            "line_discount": float(_to_decimal(line.get("discount", 0))),
            "price_source": source,
            "price_list_id": line.get("price_list_id"),
            "price_list_name": str(line.get("price_list_name") or ""),
            "price_resolution_reason": str(line.get("price_resolution_reason") or "") or None,
            "discount_percent": float(percent) if percent is not None else None,
            "reference_price": float(_to_decimal(reference_price)) if reference_price is not None else None,
            "wholesale_discount_amount": float(saving),
        })

    return jsonify({
        "success": True,
        "client_id": int(client.id) if client is not None else None,
        "customer_type": str(getattr(client, "customer_type", "minorista") or "minorista"),
        "price_list_id": getattr(client, "price_list_id", None) if client is not None else None,
        "client_price_list_name": client_price_list_name,
        "lines": result,
    })


@bp.route("/api/checkout", methods=["POST"])
@tenant_required
def api_checkout():
    payload = request.get_json(silent=True) or {}
    current_app.logger.info(
        "[sales] checkout recibido: company_id=%s user_id=%s items=%s",
        getattr(current_user, "company_id", None),
        getattr(current_user, "id", None),
        len(payload.get("items") or []) if isinstance(payload, dict) else 0,
    )
    incoming_tenant = (request.headers.get("X-Cart-Tenant") or "").strip()
    expected_tenant = _cart_tenant_key()
    if incoming_tenant != expected_tenant:
        current_app.logger.warning("[sales] tenant key invalido en checkout: incoming=%s expected=%s", incoming_tenant, expected_tenant)
        return jsonify({"error": "Carrito fuera de contexto de empresa o usuario."}), 409
    raw_items = payload.get("items", [])
    quote_prefill = _get_quote_cart_prefill()
    if (
        quote_prefill
        and payload.get("checkout_token")
        and payload.get("checkout_token") == quote_prefill.get("checkout_token")
    ):
        for key in (
            "line_discounts",
            "discount_type",
            "discount_value",
            "discount_reason",
            "discount_applied_amount",
            "surcharge_type",
            "surcharge_value",
            "surcharge_reason",
            "surcharge_applied_amount",
        ):
            if key not in payload and quote_prefill.get(key) is not None:
                payload[key] = quote_prefill[key]
    items = {}
    try:
        for item in raw_items:
            product_id = int(item.get("productId") or item.get("product_id") or 0)
            quantity = _to_float(item.get("quantity") or 0)
            if product_id > 0 and quantity > 0:
                items[str(product_id)] = quantity
    except (TypeError, ValueError):
        return jsonify({"error": "Datos de carrito invalidos."}), 400
    if not items:
        return jsonify({"error": "El carrito esta vacio."}), 400
    open_session = _require_open_cash_session(json_response=True)
    if isinstance(open_session, tuple):
        return open_session
    result = _create_sale_from_items(items, payload, json_response=True)
    return result


@bp.route("/api/mp-qr/points", methods=["GET"])
@tenant_required
def api_mp_qr_points():
    _mp_qr_trace_enter("sales.api_mp_qr_points")
    company_id = getattr(current_user, "company_id", None)
    user_id = getattr(current_user, "id", None)
    request_url = request.url
    oauth_service = MercadoPagoOAuthService()
    connection = oauth_service.get_connection(company_id=company_id)
    collector_id = str(getattr(connection, "mp_user_id", "") or "").strip() or None
    try:
        access_token = oauth_service.ensure_access_token(company_id=company_id)
    except Exception as exc:
        current_app.logger.warning(
            "MP POS list oauth error: url=%s company_id=%s user_id=%s collector_id=%s access_token_present=%s error=%s",
            request_url,
            company_id,
            user_id,
            collector_id,
            bool(access_token),
            exc,
        )
        return jsonify({
            "success": False,
            "error": str(exc),
            "points": [],
            "count": 0,
            "audit": {
                "request_url": request_url,
                "company_id": company_id,
                "user_id": user_id,
                "collector_id": collector_id,
                "access_token": "missing",
            },
        }), 400

    access_token_present = bool(access_token)

    mp_service = MercadoPagoService()
    try:
        mp_debug = mp_service.debug_fetch_pos_catalog(access_token=access_token)
    except Exception as exc:
        current_app.logger.warning(
            "MP POS list failed: url=%s company_id=%s user_id=%s collector_id=%s access_token=%s error=%s",
            request_url,
            company_id,
            user_id,
            collector_id,
            access_token_present,
            exc,
        )
        return jsonify({
            "success": False,
            "error": str(exc),
            "points": [],
            "count": 0,
            "audit": {
                "request_url": request_url,
                "company_id": company_id,
                "user_id": user_id,
                "collector_id": collector_id,
                "access_token_present": access_token_present,
            },
        }), 400

    raw_response = (mp_debug or {}).get("response")
    raw_rows = []
    if isinstance(raw_response, dict):
        maybe_rows = raw_response.get("results")
        if isinstance(maybe_rows, list):
            raw_rows = maybe_rows
    elif isinstance(raw_response, list):
        raw_rows = raw_response

    normalized_points = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        store = row.get("store") if isinstance(row.get("store"), dict) else {}
        pos_id = str(row.get("id") or "").strip()
        if not pos_id:
            continue
        normalized_points.append({
            "id": pos_id,
            "name": str(row.get("name") or row.get("title") or "POS").strip(),
            "external_id": str(row.get("external_id") or "").strip(),
            "store_id": str(row.get("store_id") or store.get("id") or "").strip(),
            "store_name": str(row.get("store_name") or store.get("name") or "").strip(),
            "status": str(row.get("status") or "").strip().lower(),
        })

    pos_count = len(normalized_points)
    zero_reason = None
    mp_status = (mp_debug or {}).get("status_code")
    if pos_count == 0:
        if isinstance(mp_status, int) and mp_status >= 400:
            zero_reason = "Mercado Pago devolvió error HTTP al consultar POS."
        elif isinstance(raw_response, dict) and "results" not in raw_response:
            zero_reason = "Mercado Pago respondió JSON sin el campo results para /pos."
        else:
            zero_reason = "La cuenta conectada no tiene POS visibles para este collector_id o no hay POS creados."

    current_app.logger.info(
        "MP POS list audit: url=%s mp_path=%s mp_http_status=%s company_id=%s user_id=%s collector_id=%s access_token_present=%s pos_count=%s mp_json=%s",
        request_url,
        (mp_debug or {}).get("path"),
        mp_status,
        company_id,
        user_id,
        collector_id,
        access_token_present,
        pos_count,
        json.dumps(raw_response, ensure_ascii=False)[:4000],
    )

    if zero_reason:
        current_app.logger.warning(
            "MP POS list empty: company_id=%s user_id=%s collector_id=%s reason=%s",
            company_id,
            user_id,
            collector_id,
            zero_reason,
        )

    return jsonify({
        "success": True,
        "status": "ok",
        "points": normalized_points,
        "count": pos_count,
        "zero_reason": zero_reason,
        "audit": {
            "request_url": request_url,
            "mp_path": (mp_debug or {}).get("path"),
            "mp_http_status": mp_status,
            "company_id": company_id,
            "user_id": user_id,
            "collector_id": collector_id,
            "access_token_present": access_token_present,
            "mp_json": raw_response,
        },
    })


@bp.route("/api/mp-qr/create", methods=["POST"])
@tenant_required
def api_mp_qr_create():
    _mp_qr_trace_enter("sales.api_mp_qr_create")
    from app import Client, Payment, PosQrCreationRequest, critical_journal_store, db, scope_query_to_company
    from services.payment_flow import expire_stale_pos_drafts

    payload = request.get_json(silent=True) or {}
    request_form = request.form.to_dict(flat=False)
    company_id = getattr(current_user, "company_id", None)
    user_id = getattr(current_user, "id", None)
    selected_pos_id = str(payload.get("mp_pos_id") or payload.get("pos_id") or "").strip()
    selected_qr_id = str(payload.get("qr_id") or payload.get("mp_qr_id") or "").strip()
    if not selected_pos_id and selected_qr_id:
        selected_pos_id = selected_qr_id
    collector_id = None
    external_reference = None
    final_total = Decimal("0.00")
    amount = Decimal("0.00")
    current_app.logger.info(
        "MP QR create request received: request_json=%s request_form=%s company_id=%s user_id=%s pos_id=%s qr_id=%s",
        payload,
        request_form,
        company_id,
        user_id,
        selected_pos_id,
        selected_qr_id,
    )

    incoming_tenant = (request.headers.get("X-Cart-Tenant") or "").strip()
    expected_tenant = _cart_tenant_key()
    if incoming_tenant != expected_tenant:
        return _api_error("Carrito fuera de contexto de empresa o usuario.", status=409)

    expired_drafts = expire_stale_pos_drafts(db.session, company_id=company_id)
    if expired_drafts:
        current_app.logger.info(
            "MP POS stale drafts expired: company_id=%s count=%s",
            company_id,
            expired_drafts,
        )
        db.session.flush()

    raw_items = payload.get("items", [])
    items = {}
    try:
        for item in raw_items:
            product_id = int(item.get("productId") or item.get("product_id") or 0)
            quantity = _to_float(item.get("quantity") or 0)
            if product_id > 0 and quantity > 0:
                items[str(product_id)] = quantity
    except (TypeError, ValueError):
        return _api_error("Datos de carrito invalidos.", status=400)

    if not items:
        return _api_error("El carrito esta vacio.", status=400)

    open_session = _require_open_cash_session(json_response=True)
    if isinstance(open_session, tuple):
        return open_session

    from stockarmobile.branch_context import get_active_branch_id, get_default_branch_id
    active_branch_id = get_active_branch_id()
    cash_session_branch_id = getattr(open_session, "branch_id", None)
    if (
        active_branch_id is not None
        and cash_session_branch_id is not None
        and int(active_branch_id) != int(cash_session_branch_id)
    ):
        return _api_error("La caja abierta no corresponde a la sucursal activa.", status=409)
    qr_branch_id = (
        cash_session_branch_id
        or active_branch_id
        or get_default_branch_id(company_id)
    )
    request_key = (request.headers.get("X-Pos-Request-Id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_key) or not qr_branch_id:
        return _api_error("Actualizá el formulario QR y verificá la sucursal antes de continuar.", status=409)
    payload_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    existing_operation = PosQrCreationRequest.query.filter_by(request_key=request_key).first()
    if existing_operation:
        return _pos_qr_request_result(existing_operation, company_id, user_id, int(qr_branch_id), payload_hash)

    # A restore can replace the commercial database with a snapshot that predates
    # this local row. The independent journal remains authoritative: never create
    # a fresh provider preference when that request key already exists there.
    try:
        journal_record = critical_journal_store.get(
            operation_type="pos_qr",
            request_key=request_key,
            company_id=int(company_id),
        )
    except Exception:
        current_app.logger.exception("No se pudo consultar el journal crítico antes de crear QR.")
        return _api_error("No se pudo verificar el historial QR. No generes otro intento.", status=503)
    if journal_record is not None:
        identity_matches = (
            int(journal_record.get("user_id") or 0) == int(user_id)
            and int(journal_record.get("branch_id") or 0) == int(qr_branch_id)
            and str(journal_record.get("payload_hash") or "") == payload_hash
        )
        if not identity_matches:
            return _api_error(
                "La clave QR ya está reservada para otra identidad o contenido.",
                status=409,
                code="pos_qr_request_conflict",
            )
        return _api_error(
            "Existe un registro QR previo en el journal, pero falta su registro comercial. "
            "No se creará otra preferencia; requiere conciliación/restauración controlada.",
            status=409,
            code="pos_qr_journal_recovery_required",
        )

    try:
        selected_client = None
        raw_client_id = payload.get("client_id") or payload.get("cliente_id")
        if raw_client_id not in (None, ""):
            try:
                selected_client_id = int(raw_client_id)
            except (TypeError, ValueError):
                return _api_error("Cliente inválido para esta empresa.", status=400)
            selected_client = scope_query_to_company(
                Client.query.filter_by(id=selected_client_id, active=True), Client
            ).first()
            if selected_client is None:
                return _api_error("El cliente seleccionado no pertenece a tu empresa.", status=400)

        lines = _calculate_lines(items, lock_for_update=True, discount_overrides=(payload.get("line_discounts") or payload.get("line_discount_overrides") or {}))
        if selected_client is not None:
            from services.wholesale_pricing_service import apply_wholesale_prices
            # QR is another POS payment method: if no wholesale tier applies,
            # collect the standard retail amount already resolved for each line.
            lines = apply_wholesale_prices(lines, company_id=company_id, client=selected_client)
        sale_totals = PricingService.calculate(
            [{"price": line["price"], "quantity": line["quantity"], "line_discount": line["discount"]} for line in lines],
            payload,
        )
        final_total = sale_totals["total"]
        amount = final_total
        currency = "ARS"
        description = f"StockArmobile POS - {company_id}"
        snapshot_items = [
            {
                "productId": int(line["product"].id),
                "name": str(line["product"].name or ""),
                "price": float(line["price"]),
                "quantity": float(line["quantity"]),
                "discount": float(line["discount"] or 0),
                "price_source": line.get("price_source", "minorista"),
                "price_list_id": line.get("price_list_id"),
                "wholesale_discount_percent": line.get("wholesale_discount_percent"),
                "wholesale_reference_price": line.get("wholesale_reference_price"),
                "barcode": str(line["product"].barcode or ""),
            }
            for line in lines
        ]
        snapshot = _pos_qr_snapshot(
            snapshot_items,
            payload,
            total_amount=final_total,
            currency=currency,
            branch_id=qr_branch_id,
            cash_session_id=getattr(open_session, "id", None),
        )

        draft_payment = Payment(
            payment_id=None,
            preference_id="",
            external_reference="",
            company_id=company_id,
            user_id=current_user.id,
            amount=final_total,
            currency=currency,
            status="pending",
            payment_method="QR Mercado Pago",
            provider="mercadopago_pos",
            reference="pos_draft",
            payload_json=json.dumps({
                "flow": "pos_sale",
                "snapshot": snapshot,
            }, ensure_ascii=False),
        )
        db.session.add(draft_payment)
        db.session.flush()
        external_reference = (
            f"flow:pos_sale|draft_payment_id:{draft_payment.id}|company_id:{company_id}|user_id:{current_user.id}|"
            f"branch_id:{qr_branch_id or ''}|cash_session_id:{getattr(open_session, 'id', '')}|"
            f"cart_hash:{snapshot['cart_hash']}"
        )
        oauth_service = MercadoPagoOAuthService()
        connection = oauth_service.get_connection(company_id=company_id)
        collector_id = str(getattr(connection, "mp_user_id", "") or "").strip() or None
        if not collector_id:
            db.session.rollback()
            return _api_error("No se pudo verificar la cuenta de Mercado Pago vinculada.", status=409)
        try:
            access_token = oauth_service.ensure_access_token(company_id=company_id)
        except Exception as exc:
            db.session.rollback()
            current_app.logger.warning(
                "MP QR create blocked: company_id=%s user_id=%s pos_id=%s qr_id=%s collector_id=%s access_token=%s error=%s",
                company_id,
                user_id,
                selected_pos_id,
                selected_qr_id,
                collector_id,
                "missing",
                exc,
            )
            return _api_error(str(exc), status=400)

        current_app.logger.info(
            "MP QR create token resolved: company_id=%s user_id=%s pos_id=%s qr_id=%s collector_id=%s access_token=%s amount=%s description=%s",
            company_id,
            user_id,
            selected_pos_id,
            selected_qr_id,
            collector_id,
            f"{str(access_token)[:8]}..." if access_token else "missing",
            float(final_total),
            description,
        )
        mp_service = MercadoPagoService()
        pos_debug = None
        try:
            pos_debug = mp_service.debug_fetch_pos_catalog(access_token=access_token)
            current_app.logger.info(
                "MP QR audit: company_id=%s endpoint=%s http_status=%s pos_count=%s response=%s",
                company_id,
                pos_debug.get("path"),
                pos_debug.get("status_code"),
                pos_debug.get("pos_count"),
                json.dumps(pos_debug.get("response"), ensure_ascii=False)[:1500],
            )
        except Exception as exc:
            current_app.logger.warning("MP QR audit POS probe failed: company_id=%s error=%s", company_id, exc)

        available_pos_ids = _extract_pos_ids_from_debug_response(pos_debug)
        if selected_qr_id and not selected_pos_id:
            selected_pos_id = selected_qr_id

        current_app.logger.info(
            "MP QR create preflight: company_id=%s user_id=%s pos_id=%s qr_id=%s collector_id=%s pos_exists=%s token_exists=%s mp_probe_status=%s mp_probe_pos_count=%s",
            company_id,
            user_id,
            selected_pos_id,
            selected_qr_id,
            collector_id,
            selected_pos_id in available_pos_ids if selected_pos_id and available_pos_ids else None,
            bool(access_token),
            (pos_debug or {}).get("status_code"),
            (pos_debug or {}).get("pos_count"),
        )

        if available_pos_ids and not selected_pos_id:
            db.session.rollback()
            return _api_error("Debes seleccionar un QR/POS de Mercado Pago para generar el cobro.", status=400)
        if selected_pos_id and available_pos_ids and selected_pos_id not in available_pos_ids:
            db.session.rollback()
            return _api_error("El QR/POS seleccionado no pertenece a la cuenta conectada.", status=400)

        metadata = {
            "draft_payment_id": draft_payment.id,
            "cart_hash": snapshot["cart_hash"],
            "total_amount": float(final_total),
            "branch_id": qr_branch_id,
            "cash_session_id": getattr(open_session, "id", None),
            "pos_id": selected_pos_id or None,
            "qr_id": selected_qr_id or None,
            "collector_id": collector_id,
        }
        draft_payment.external_reference = external_reference
        operation = PosQrCreationRequest(
            request_key=request_key, company_id=company_id, user_id=user_id,
            branch_id=int(qr_branch_id), payload_hash=payload_hash,
            payment_id=draft_payment.id, external_reference=external_reference,
            collector_id=collector_id, state="processing",
            expected_json=json.dumps({
                "title": description,
                "amount": str(final_total), "currency": currency,
                "snapshot_hash": hashlib.sha256(
                    json.dumps(snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).hexdigest(),
                "metadata": {"flow": "pos_sale", "company_id": company_id,
                             "user_id": user_id, **metadata},
            }, ensure_ascii=False),
        )
        db.session.add(operation)
        _sync_pos_qr_critical_journal(
            operation,
            state="processing",
            audit_event="external_creation_started",
        )
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            existing_operation = PosQrCreationRequest.query.filter_by(request_key=request_key).first()
            if existing_operation is None:
                raise
            return _pos_qr_request_result(existing_operation, company_id, user_id, int(qr_branch_id), payload_hash)

        current_app.logger.info(
            "MP QR create request to MP: company_id=%s user_id=%s pos_id=%s qr_id=%s collector_id=%s external_reference=%s amount=%s description=%s",
            company_id,
            user_id,
            selected_pos_id,
            selected_qr_id,
            collector_id,
            external_reference,
            float(final_total),
            description,
        )

        try:
            preference = mp_service.create_pos_checkout_preference(
                title=description,
                amount=float(final_total),
                currency=currency,
                external_reference=external_reference,
                company_id=company_id,
                user_id=current_user.id,
                access_token=access_token,
                metadata=metadata,
            )
            if not preference.get("id") or not (preference.get("init_point") or preference.get("sandbox_init_point")):
                raise ValueError("Mercado Pago no devolvió una preferencia completa.")
        except Exception as exc:
            db.session.rollback()
            operation = PosQrCreationRequest.query.filter_by(request_key=request_key).with_for_update().first()
            if operation and operation.state == "processing":
                operation.state = "uncertain"
                _sync_pos_qr_critical_journal(
                    operation,
                    state="uncertain",
                    external_created=False,
                    audit_event="external_response_lost",
                )
                db.session.commit()
            current_app.logger.error(
                "MP QR create failed at MP call: company_id=%s user_id=%s pos_id=%s qr_id=%s collector_id=%s external_reference=%s amount=%s",
                company_id,
                user_id,
                selected_pos_id,
                selected_qr_id,
                collector_id,
                external_reference,
                float(final_total),
                exc_info=True,
            )
            current_app.logger.error(
                "MP QR create except response path (inner MP call): about to return JSON error. exception=%s company_id=%s user_id=%s collector_id=%s external_reference=%s amount=%s pos_id=%s",
                exc.__class__.__name__,
                company_id,
                user_id,
                collector_id,
                external_reference,
                float(final_total),
                selected_pos_id,
            )
            return _api_error(
                "Cobro QR en verificación. No generes otro; consultá su resultado.",
                status=409, code="pos_qr_verification_required",
            )
        operation = PosQrCreationRequest.query.filter_by(request_key=request_key).with_for_update().populate_existing().one()
        db.session.refresh(draft_payment)
        if operation.state == "confirmed":
            if str(draft_payment.preference_id or "") != str(preference["id"]):
                return _api_error("Preferencias QR inconsistentes. Requiere revisión manual.", status=409)
            return _pos_qr_request_result(operation, company_id, user_id, int(qr_branch_id), payload_hash)
        draft_payment.preference_id = preference.get("id")
        draft_payment.external_reference = external_reference
        draft_payment.reference = f"pos_draft:{draft_payment.id}"
        checkout_url = preference.get("init_point") or preference.get("sandbox_init_point") or ""
        qr_preview = {
            "qr_data_uri": _qr_data_uri(checkout_url) if checkout_url else "",
        }
        _set_pos_qr_draft({
            "payment_db_id": draft_payment.id,
            "preference_id": preference.get("id"),
            "checkout_url": checkout_url,
            "qr_data_uri": qr_preview.get("qr_data_uri") or "",
            "cart_hash": snapshot["cart_hash"],
            "branch_id": qr_branch_id,
            "cash_session_id": getattr(open_session, "id", None),
        })
        result = {
            "success": True,
            "status": "created",
            "payment_id": draft_payment.id,
            "preference_id": draft_payment.preference_id,
            "status_url": url_for("sales.api_mp_qr_status", draft_id=draft_payment.id),
            "finalize_url": url_for("sales.api_mp_qr_finalize", draft_id=draft_payment.id),
            "checkout_url": checkout_url,
            "qr_data_uri": qr_preview.get("qr_data_uri") or "",
            "total": float(final_total),
            "currency": currency,
            "status_label": "Pendiente de aprobación",
            "mp_pos_audit": {
                "endpoint": (pos_debug or {}).get("path"),
                "http_status": (pos_debug or {}).get("status_code"),
                "pos_count": (pos_debug or {}).get("pos_count"),
                "response": (pos_debug or {}).get("response"),
            },
        }
        operation.state = "confirmed"
        operation.response_json = json.dumps(result, ensure_ascii=False)
        _sync_pos_qr_critical_journal(
            operation,
            state="confirmed",
            external_id=preference.get("id"),
            external_created=True,
            audit_event="external_preference_confirmed",
        )
        db.session.commit()
        return jsonify(result)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.error("Error creando QR Mercado Pago POS", exc_info=True)
        current_app.logger.error(
            "MP QR create except response path (outer): about to return JSON error. exception=%s company_id=%s user_id=%s collector_id=%s external_reference=%s amount=%s pos_id=%s",
            exc.__class__.__name__,
            locals().get("company_id"),
            locals().get("user_id"),
            locals().get("collector_id"),
            locals().get("external_reference"),
            float(locals().get("amount") or 0),
            locals().get("selected_pos_id"),
        )
        return _api_exception("No se pudo generar el QR de Mercado Pago", exc, status=400,
            company_id=company_id,
            user_id=user_id,
            collector_id=collector_id,
            external_reference=locals().get("external_reference"),
            amount=float(locals().get("amount") or 0),
            pos_id=selected_pos_id,
            qr_id=selected_qr_id,
        )


@bp.route("/api/mp-qr/status", methods=["GET"])
@tenant_required
def api_mp_qr_status():
    _mp_qr_trace_enter("sales.api_mp_qr_status")
    from app import Payment
    from services.payment_flow import is_stale_pos_draft

    draft_id = request.args.get("draft_id", type=int)
    if not draft_id:
        return jsonify({"error": "draft_id requerido"}), 400
    payment = Payment.query.filter_by(id=draft_id, company_id=getattr(current_user, "company_id", None)).first_or_404()
    payload = json.loads(payment.payload_json) if payment.payload_json else {}
    approved_at = payment.paid_at or payment.updated_at
    status = (payment.status or "pending").lower()
    if is_stale_pos_draft(payment) and status in {"pending", "in_process", "authorized"}:
        status = "expired"
    can_process = status == "approved"
    return jsonify({
        "payment_id": payment.id,
        "status": status,
        "status_label": (
            "Pago recibido"
            if status == "approved"
            else "Pago pendiente"
            if status in {"pending", "in_process", "authorized"}
            else "Borrador expirado"
            if status == "expired"
            else status.title()
        ),
        "amount": float(payment.amount or 0),
        "currency": payment.currency or "ARS",
        "payment_method": payment.payment_method or "QR Mercado Pago",
        "operation_number": payment.payment_id or payment.preference_id or f"pos-{payment.id}",
        "approved_at": approved_at.strftime("%Y-%m-%d %H:%M") if approved_at else None,
        "can_process_sale": can_process,
        "sale_id": payload.get("sale_id"),
        "finalize_url": url_for("sales.api_mp_qr_finalize", draft_id=payment.id),
    })


@bp.route("/api/mp-qr/finalize", methods=["POST"])
@tenant_required
def api_mp_qr_finalize():
    _mp_qr_trace_enter("sales.api_mp_qr_finalize")
    from app import Payment, Sale, db, record_audit, scope_query_to_company

    payload = request.get_json(silent=True) or {}
    draft_id = request.args.get("draft_id", type=int) or _to_float(payload.get("draft_id"), 0)
    draft_id = int(draft_id) if draft_id else None
    if not draft_id:
        return jsonify({"error": "draft_id requerido"}), 400

    open_session = _require_open_cash_session(json_response=True)
    if isinstance(open_session, tuple):
        return open_session

    payment = Payment.query.filter_by(id=draft_id, company_id=getattr(current_user, "company_id", None)).first_or_404()
    if (payment.status or "").lower() != "approved":
        return jsonify({"error": "El pago aun no fue aprobado."}), 409

    draft_payload = json.loads(payment.payload_json) if payment.payload_json else {}
    existing_sale_id = draft_payload.get("sale_id")
    if existing_sale_id:
        existing_sale = scope_query_to_company(Sale.query, Sale).filter(Sale.id == int(existing_sale_id)).first()
        if existing_sale:
            return jsonify({"sale_id": existing_sale.id, "redirect_url": url_for("sales.success", sale_id=existing_sale.id)})

    snapshot = draft_payload.get("snapshot") or {}
    from stockarmobile.branch_context import get_active_branch_id
    branch_error = _pos_qr_branch_context_error(
        snapshot,
        company_id=getattr(current_user, "company_id", None),
        active_branch_id=get_active_branch_id(),
        cash_session_branch_id=getattr(open_session, "branch_id", None),
    )
    if branch_error:
        return jsonify({"error": branch_error, "code": "branch_context_mismatch"}), 409

    items = snapshot.get("items") or []
    if not items:
        return jsonify({"error": "No hay items para procesar."}), 400

    sale_payload = {
        "client_id": snapshot.get("client_id") or "",
        "checkout_token": snapshot.get("checkout_token") or "",
        "quote_id": snapshot.get("quote_id") or "",
        "metodo_pago": "QR Mercado Pago",
        "payment_method": "QR Mercado Pago",
        "monto_pago": payment.amount,
        "document_type": snapshot.get("document_type") or "venta",
        "requiere_comprobante": snapshot.get("requiere_comprobante"),
        "tipo_comprobante": snapshot.get("tipo_comprobante"),
        "observacion_comprobante": snapshot.get("observacion_comprobante"),
        "note": snapshot.get("note") or "",
        "qr_reference": payment.payment_id or payment.preference_id or f"pos-{payment.id}",
        "status": SALE_STATUS_CONFIRMED,
        "general_discount": snapshot.get("descuento_general") or 0,
        "surcharge": snapshot.get("recargo") or 0,
        "discount_type": snapshot.get("discount_type"),
        "discount_value": snapshot.get("discount_value"),
        "discount_reason": snapshot.get("discount_reason"),
        "discount_applied_amount": snapshot.get("discount_applied_amount"),
        "surcharge_type": snapshot.get("surcharge_type"),
        "surcharge_value": snapshot.get("surcharge_value"),
        "surcharge_reason": snapshot.get("surcharge_reason"),
        "surcharge_applied_amount": snapshot.get("surcharge_applied_amount"),
        "tax_amount": snapshot.get("tax_amount") or 0,
        "charges_json": snapshot.get("charges_json"),
        "pos_expected_total": float(payment.amount or 0),
    }

    result = _create_sale_from_items(
        {str(item["productId"]): item["quantity"] for item in items},
        sale_payload,
        json_response=True,
        trusted_line_snapshots=items,
    )
    if hasattr(result, "json"):
        data = result.get_json() if hasattr(result, "get_json") else None
    else:
        data = result
    if not isinstance(data, dict) or not data.get("sale_id"):
        return result

    sale_id = data["sale_id"]
    payment.reference = f"sale_id:{sale_id}"
    payment.payload_json = json.dumps({**draft_payload, "sale_id": sale_id}, ensure_ascii=False)
    record_audit(action="pos_qr_finalize", entity="sale", entity_id=sale_id, detail=f"POS QR finalizado con pago {payment.payment_id or payment.preference_id}")
    db.session.commit()
    _set_pos_qr_draft(None)
    return jsonify({"sale_id": sale_id, "redirect_url": data.get("redirect_url")})


def _create_sale_from_items(items, data, json_response=False, *, trusted_line_snapshots=None):
    service = SaleService(
        require_open_cash_session=_require_open_cash_session,
        calculate_lines=_calculate_lines,
        mark_quote_as_converted=_mark_quote_as_converted_from_checkout_token,
        cart_key=_cart_key,
        to_decimal=to_decimal,
    )
    return service.create_sale_from_items(
        items=items,
        data=data,
        json_response=json_response,
        trusted_line_snapshots=trusted_line_snapshots,
    )


@bp.route("/success/<int:sale_id>")
@tenant_required
def success(sale_id):
    from app import FiscalDocument, Sale, SaleItem, scope_query_to_company

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)), Sale).filter(Sale.id == sale_id).first_or_404()
    latest_fiscal_sale_document = (
        FiscalDocument.query.filter_by(
            company_id=sale.company_id,
            source_type="sale",
            source_id=sale.id,
        )
        .order_by(FiscalDocument.id.desc())
        .first()
    )
    authorized_fiscal_sale_document = (
        FiscalDocument.query.filter_by(
            company_id=sale.company_id,
            source_type="sale",
            source_id=sale.id,
            status="authorized",
        )
        .order_by(FiscalDocument.id.desc())
        .first()
    )
    ticket_html = _ticket_text(sale, fiscal_document=authorized_fiscal_sale_document)
    return render_template(
        "ventas/success.html",
        sale=sale,
        ticket_html=ticket_html,
        pdf_url=url_for("qr_labels.generate_pdf_ticket", sale_id=sale.id),
        latest_fiscal_sale_document=latest_fiscal_sale_document,
        authorized_fiscal_sale_document=authorized_fiscal_sale_document,
        can_issue_arca_pos=_can_issue_arca_pos(),
        arca_pos_sale_document_enabled=_arca_sale_document_enabled(sale),
    )


@bp.route("/<int:sale_id>")
@tenant_required
def view_sale(sale_id):
    from app import Client, Company, FiscalDocument, Sale, SaleItem, SaleModificationHistory, scope_query_to_company

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)), Sale).filter(Sale.id == sale_id).first_or_404()
    clients = scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all()
    modification_history = []
    if getattr(current_user, "role", None) in {"admin", "superadmin"}:
        modification_history = scope_query_to_company(
            SaleModificationHistory.query.options(selectinload(SaleModificationHistory.user)).filter_by(sale_id=sale.id).order_by(SaleModificationHistory.created_at.desc()),
            SaleModificationHistory,
        ).all()
    authorized_export_fiscal_document = FiscalDocument.query.filter_by(
        company_id=sale.company_id,
        source_type="sale",
        source_id=sale.id,
        status="authorized",
    ).order_by(FiscalDocument.id.desc()).first()
    latest_fiscal_sale_document = (
        FiscalDocument.query.filter_by(
            company_id=sale.company_id,
            source_type="sale",
            source_id=sale.id,
        )
        .order_by(FiscalDocument.id.desc())
        .first()
    )
    from services.business_billing_service import BusinessBillingService
    billing_company = Company.query.filter_by(id=sale.company_id).first()
    billing_config = BusinessBillingService.load_config(billing_company) if billing_company else {}
    fiscal_profile = billing_config.get("fiscal") if isinstance(billing_config, dict) else {}
    try:
        issuer_iva_condition_id = int((fiscal_profile or {}).get("iva_condition_id"))
    except (TypeError, ValueError):
        issuer_iva_condition_id = None
    fiscal_environment = None
    try:
        from services.fiscal.connection_service import resolve_connection
        _tenant, selected_fiscal_profile = resolve_connection(
            company_id=sale.company_id,
            require_ready=False,
        )
        fiscal_environment = selected_fiscal_profile.environment
    except Exception:
        # The sale detail remains available when ARCA is not configured. The
        # issuance endpoint still performs the authoritative profile checks.
        fiscal_environment = None
    return render_template(
        "ventas/view.html",
        sale=sale,
        items=sale.items,
        modification_history=modification_history,
        clients=clients,
        authorized_export_fiscal_document=authorized_export_fiscal_document,
        latest_fiscal_sale_document=latest_fiscal_sale_document,
        issuer_iva_condition_id=issuer_iva_condition_id,
        fiscal_environment=fiscal_environment,
        can_issue_arca_pos=_can_issue_arca_pos(),
        arca_pos_sale_document_enabled=bool(
            (billing_config.get("documents_enabled") or {}).get(
                str(sale.tipo_comprobante or "").strip().lower()
            )
        ),
    )


@bp.route("/<int:sale_id>/edit", methods=["GET", "POST"])
@tenant_required
def edit(sale_id):
    from app import Client, Product, Sale, SaleItem, scope_query_to_company

    if getattr(current_user, "role", None) not in {"admin", "superadmin"}:
        abort(403)

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)), Sale).filter(Sale.id == sale_id).first_or_404()
    clients = scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all()
    products = scope_query_to_company(Product.query.order_by(Product.name), Product).all()
    from stockarmobile.branch_inventory import available_stock
    for product in products:
        product.branch_stock_display = (
            available_stock(product, sale.branch_id)
            if sale.branch_id is not None else float(product.stock or 0)
        )
    existing_line_discount_total = sum(_to_decimal(item.discount or 0) for item in sale.items)
    order_discount_default = max(_to_decimal(sale.discount or 0) - existing_line_discount_total, Decimal("0.00"))
    payment_methods = [
        ("EFECTIVO", "Efectivo"),
        ("TRANSFERENCIA", "Transferencia"),
        ("MERCADO PAGO", "Mercado Pago"),
        ("DEBITO", "Débito"),
        ("CREDITO", "Crédito"),
    ]
    if request.method == "POST":
        reason = (request.form.get("change_reason") or "").strip()
        if not reason:
            flash("Debes indicar el motivo del cambio.", "warning")
            return render_template(
                "ventas/edit_sale.html",
                sale=sale,
                clients=clients,
                products=products,
                payment_methods=payment_methods,
                order_discount_default=order_discount_default,
            )
        service = SaleService(
            require_open_cash_session=_require_open_cash_session,
            calculate_lines=_calculate_lines,
            mark_quote_as_converted=_mark_quote_as_converted_from_checkout_token,
            cart_key=_cart_key,
            to_decimal=to_decimal,
        )
        service.update_sale(
            sale=sale,
            form=request.form,
            reason=reason,
            current_open_cash_session=_current_open_cash_session,
            sale_snapshot=_sale_snapshot,
            json_dumps=_json_dumps,
        )
        flash("Venta actualizada correctamente.", "success")
        return redirect(url_for("sales.view_sale", sale_id=sale.id))

    return render_template(
        "ventas/edit_sale.html",
        sale=sale,
        clients=clients,
        products=products,
        payment_methods=payment_methods,
        order_discount_default=order_discount_default,
    )


@bp.route("/<int:sale_id>/comprobante-emitido", methods=["POST"])
@tenant_required
def mark_comprobante_issued(sale_id):
    from app import Sale, db

    sale = _sale_accessible_query(Sale.query, Sale).filter(Sale.id == sale_id).first_or_404()
    if not bool(sale.requiere_comprobante):
        flash("La venta no tiene comprobante solicitado.", "warning")
        return redirect(url_for("sales.view_sale", sale_id=sale.id))
    if str(getattr(sale, "tipo_comprobante", "") or "").strip().lower() == "factura_e":
        if (getattr(current_user, "role", None) or "").strip().lower() != "admin":
            abort(403)
        from app import Company
        from services.business_billing_service import BusinessBillingService
        company = Company.query.filter_by(id=sale.company_id).first()
        config = BusinessBillingService.load_config(company) if company else {}
        enabled_documents = config.get("documents_enabled") if isinstance(config, dict) else {}
        if not bool((enabled_documents or {}).get("factura_e")):
            flash("Factura E no está habilitada en Tipos de comprobantes para esta empresa.", "warning")
            return redirect(url_for("sales.view_sale", sale_id=sale.id))
        fiscal = config.get("fiscal") if isinstance(config, dict) else {}
        try:
            issuer_iva_condition_id = int((fiscal or {}).get("iva_condition_id"))
        except (TypeError, ValueError):
            issuer_iva_condition_id = None
        if issuer_iva_condition_id != 6:
            flash("La Factura E de este emisor debe marcarse emitida únicamente después de autorización por el flujo fiscal correspondiente.", "warning")
            return redirect(url_for("sales.view_sale", sale_id=sale.id))
    
    sale.comprobante_emitido = True
    db.session.commit()
    flash("Comprobante marcado como emitido.", "success")
    return redirect(url_for("sales.view_sale", sale_id=sale.id))


@bp.route("/<int:sale_id>/delete", methods=["POST"])
@tenant_required
def delete_sale(sale_id):
    from app import Product, Sale, SaleItem, db, scope_query_to_company

    if getattr(current_user, "role", None) != "admin":
        abort(403)

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)), Sale).filter(Sale.id == sale_id).first_or_404()

    service = SaleService(
        require_open_cash_session=_require_open_cash_session,
        calculate_lines=_calculate_lines,
        mark_quote_as_converted=_mark_quote_as_converted_from_checkout_token,
        cart_key=_cart_key,
        to_decimal=to_decimal,
    )
    # Resolve the item product through the active tenant scope. Never trust
    # the ORM relationship alone when repairing historical inventory rows.
    resolve_product = lambda item: scope_query_to_company(
        db.session.query(Product), Product
    ).filter(Product.id == item.product_id).first()

    if ValidationService.can_hard_delete(getattr(sale, "status", None)):
        service.delete_sale(
            sale=sale,
            resolve_product_for_item=resolve_product,
        )
        flash("Borrador de venta eliminado y stock restaurado.", "success")
    else:
        service.annul_sale(
            sale=sale,
            resolve_product_for_item=resolve_product,
            detail=f"Venta #{sale.id} anulada desde el panel administrativo.",
        )
        flash("Venta anulada correctamente. Se conservó el historial y se restauró el stock.", "success")
    return redirect(request.referrer or url_for("company_billing.company_settings", panel="stats"))


@bp.route("/<int:sale_id>/imprimir-ticket")
@tenant_required
def print_ticket(sale_id):
    from app import Sale, SaleItem

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)), Sale).filter(Sale.id == sale_id).first_or_404()
    response = make_response(_ticket_text(sale))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    return response


@bp.route("/<int:sale_id>/ticket")
@tenant_required
def thermal_ticket(sale_id):
    from app import Company, Sale, SaleItem
    from services.sales.receipt_service import ReceiptService

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first_or_404()
    sale = _sale_ticket_accessible_query(
        Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)),
        Sale,
    ).filter(Sale.id == sale_id).first_or_404()
    authorized_fiscal_document = _authorized_fiscal_document_for_sale(sale)
    fiscal_lines = ReceiptService.fiscal_lines(authorized_fiscal_document)
    qr_data = _fiscal_ticket_qr_data(authorized_fiscal_document)
    ticket_context = ReceiptService.ticket_context(company=company, sale=sale)
    ticket_brand = ticket_context["ticket_name"]
    return render_template(
        "ventas/ticket.html",
        sale=sale,
        rows=_ticket_rows(sale),
        charge_rows=_ticket_charge_rows(sale),
        ticket_text=_ticket_text(sale, ticket_brand=ticket_brand, fiscal_document=authorized_fiscal_document),
        ticket_brand=ticket_brand,
        ticket_note=_ticket_note(sale, ticket_brand=ticket_brand),
        ticket_context=ticket_context,
        printer_settings=ticket_context["printer_settings"],
        authorized_fiscal_document=authorized_fiscal_document,
        fiscal_lines=fiscal_lines,
        fiscal_print_footer=" | ".join(fiscal_lines),
        fiscal_qr_data_uri=qr_data["fiscal_qr_data_uri"],
        fiscal_qr_url=qr_data["fiscal_qr_url"],
        can_issue_arca_pos=_can_issue_arca_pos(),
    )


@bp.route("/<int:sale_id>/print-thermal", methods=["POST"])
@tenant_required
def print_thermal_ticket(sale_id):
    from app import Company, Sale, SaleItem
    from services.thermal_printer_service import ThermalPrinterService

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first_or_404()
    sale = _sale_ticket_accessible_query(
        Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)),
        Sale,
    ).filter(Sale.id == sale_id).first_or_404()
    authorized_fiscal_document = _authorized_fiscal_document_for_sale(sale)
    result = ThermalPrinterService().print_sale_ticket(
        company,
        sale,
        fiscal_document=authorized_fiscal_document,
    )
    if result.printed:
        flash("Ticket enviado a la impresora térmica.", "success")
    else:
        flash("No hay impresora térmica configurada o no se pudo imprimir. Se abrió el ticket web.", "warning")
    return redirect(url_for("sales.thermal_ticket", sale_id=sale.id))


@bp.route("/exportar-ventas/csv")
@tenant_required
def export_sales_csv():
    from app import Sale, scope_query_to_company

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Cliente", "Subtotal", "Descuento", "Total", "Iva", "Fecha"])
    for sale in _sale_accessible_query(Sale.query, Sale).order_by(Sale.date.desc()).all():
        writer.writerow([sale.id, sale.customer or "", f"{sale.subtotal:.2f}", f"{sale.discount:.2f}", f"{sale.total_amount:.2f}", f"{sale.tax:.2f}", f"{sale.date:%Y-%m-%d}"])
    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="ventas_{utcnow():%Y%m%d}.csv"'
    return response


@bp.route("/exportar-ventas/excel")
@tenant_required
def export_sales_excel():
    from openpyxl import Workbook
    from app import Sale

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Ventas"
    sheet.append(["ID", "Cliente", "Subtotal", "Descuento", "Total", "IVA", "Fecha"])
    for sale in _sale_accessible_query(Sale.query, Sale).order_by(Sale.date.desc(), Sale.id.desc()).all():
        sheet.append([
            sale.id, sale.customer or "", float(sale.subtotal or 0), float(sale.discount or 0),
            float(sale.total_amount or 0), float(sale.tax or 0),
            sale.date.strftime("%Y-%m-%d %H:%M:%S") if sale.date else "",
        ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column in sheet.columns:
        width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 32)
        sheet.column_dimensions[column[0].column_letter].width = width
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return make_response(buffer.getvalue(), 200, {
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "Content-Disposition": 'attachment; filename="ventas_{}.xlsx"'.format(utcnow().strftime("%Y%m%d")),
    })


@bp.route("/exportar-ventas/pdf")
@tenant_required
def export_sales_pdf():
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph
    from app import Sale

    buffer = BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=10 * mm, leftMargin=10 * mm, topMargin=10 * mm, bottomMargin=10 * mm)
    styles = getSampleStyleSheet()
    rows = [["ID", "Cliente", "Subtotal", "Descuento", "Total", "IVA", "Fecha"]]
    for sale in _sale_accessible_query(Sale.query, Sale).order_by(Sale.date.desc(), Sale.id.desc()).all():
        rows.append([
            str(sale.id), sale.customer or "",
            "${:.2f}".format(float(sale.subtotal or 0)), "${:.2f}".format(float(sale.discount or 0)),
            "${:.2f}".format(float(sale.total_amount or 0)), "${:.2f}".format(float(sale.tax or 0)),
            sale.date.strftime("%Y-%m-%d %H:%M:%S") if sale.date else "",
        ])
    table = Table(rows, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e9eef5")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.grey),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    document.build([Paragraph("<b>Ventas</b>", styles["Title"]), table])
    buffer.seek(0)
    return make_response(buffer.getvalue(), 200, {
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="ventas_{}.pdf"'.format(utcnow().strftime("%Y%m%d")),
    })

@bp.route("/api/ventas/<int:sale_id>")
@tenant_required
def api_sale(sale_id):
    from app import Sale, SaleItem

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)), Sale).filter(Sale.id == sale_id).first_or_404()
    return jsonify(
        {
            "id": sale.id,
            "customer": sale.customer,
            "date": sale.date.isoformat() if sale.date else None,
            "subtotal": sale.subtotal,
            "discount": sale.discount,
            "tax": sale.tax,
            "total_amount": sale.total_amount,
            "items": [
                {"id": i.id, "product_name": i.product.name if i.product else "", "unit_measure": i.product.unit_measure if i.product else "", "quantity": i.quantity, "price": i.price, "subtotal": i.total_amount}
                for i in sale.items
            ],
        }
    )


@bp.route("/api/recent")
@tenant_required
def api_recent_sales():
    from app import Sale

    sales = _sale_accessible_query(Sale.query, Sale).order_by(Sale.date.desc()).limit(20).all()
    return jsonify(
        {
            "sales": [
                {
                    "id": sale.id,
                    "customer": sale.customer or "",
                    "date": sale.date.isoformat() if sale.date else None,
                    "total_amount": float(sale.total_amount or 0),
                    "requiere_comprobante": bool(getattr(sale, "requiere_comprobante", False)),
                    "tipo_comprobante": getattr(sale, "tipo_comprobante", None),
                    "comprobante_emitido": bool(getattr(sale, "comprobante_emitido", False)),
                }
                for sale in sales
            ]
        }
    )


def _authorized_fiscal_document_for_sale(sale):
    """Load only the authorized fiscal document belonging to this tenant's sale."""
    from app import FiscalDocument

    if sale is None or not getattr(sale, "company_id", None):
        return None
    return (
        FiscalDocument.query.filter_by(
            company_id=sale.company_id,
            source_type="sale",
            source_id=sale.id,
            status="authorized",
        )
        .order_by(FiscalDocument.id.desc())
        .first()
    )


def _fiscal_ticket_qr_data(fiscal_document):
    """Build the official ARCA QR image/URL; never fabricate one for a pending CAE."""
    if not fiscal_document:
        return {"fiscal_qr_data_uri": None, "fiscal_qr_url": None}
    try:
        from services.sales.receipt_service import ReceiptService

        if not ReceiptService.fiscal_lines(fiscal_document):
            return {"fiscal_qr_data_uri": None, "fiscal_qr_url": None}
        import base64
        from services.fiscal.qr_service import build_qr_url, create_qr_png

        qr_buffer = create_qr_png(fiscal_document, box_size=4)
        encoded = base64.b64encode(qr_buffer.getvalue()).decode("ascii")
        return {
            "fiscal_qr_data_uri": f"data:image/png;base64,{encoded}",
            "fiscal_qr_url": build_qr_url(fiscal_document),
        }
    except Exception:
        current_app.logger.warning(
            "No se pudo preparar el QR ARCA para el ticket de la venta %s.",
            getattr(fiscal_document, "source_id", None),
            exc_info=True,
        )
        return {"fiscal_qr_data_uri": None, "fiscal_qr_url": None}


def _ticket_context(sale=None):
    from app import Company

    company_id = (
        getattr(sale, "company_id", None)
        or getattr(current_user, "company_id", None)
    )
    company = Company.query.filter_by(id=company_id).first() if company_id else None
    return ReceiptService.ticket_context(company=company, sale=sale)


def _ticket_brand_name(sale=None):
    return _ticket_context(sale).get("ticket_name") or "STOCK ARMOBILE"


def _ticket_text(sale, ticket_brand=None, fiscal_document=None):
    return ReceiptService.ticket_text(
        sale,
        ticket_brand=(ticket_brand or _ticket_brand_name(sale) or "STOCK ARMOBILE"),
        fiscal_document=fiscal_document,
    )


def _ticket_rows(sale):
    return ReceiptService.ticket_rows(sale)


def _ticket_charge_rows(sale):
    return ReceiptService.charge_rows(sale)


def _ticket_note(sale, ticket_brand=None):
    return ReceiptService.ticket_note(
        sale,
        ticket_brand=(ticket_brand or _ticket_brand_name(sale) or "STOCK ARMOBILE"),
    )


def _public_share_serializer():
    return URLSafeTimedSerializer(current_app.config.get("SECRET_KEY", "stockarmobile-dev-secret"))


def _build_public_sale_ticket_url(sale_id: int) -> str:
    token = _public_share_serializer().dumps({"sale_id": int(sale_id)}, salt=SALE_PUBLIC_TOKEN_SALT)
    return url_for("sales.public_ticket", token=token, _external=True)


def _sale_id_from_public_token(token: str) -> int | None:
    try:
        payload = _public_share_serializer().loads(
            token,
            salt=SALE_PUBLIC_TOKEN_SALT,
            max_age=SALE_PUBLIC_TOKEN_MAX_AGE_SECONDS,
        )
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict):
        return None
    sale_id = payload.get("sale_id")
    try:
        return int(sale_id)
    except (TypeError, ValueError):
        return None


def _build_whatsapp_link(sale, phone=None):
    public_url = _build_public_sale_ticket_url(sale.id)
    document_label = "Comprobante" if bool(getattr(sale, "requiere_comprobante", False)) else "Ticket"
    return build_whatsapp_share_url(
        phone=phone,
        message=_ticket_text_for_whatsapp(sale),
        document_url=public_url,
        document_label=document_label,
    )


def _ticket_text_for_whatsapp(sale):
    return ReceiptService.whatsapp_text(sale, _ticket_brand_name(sale))


@bp.route("/<int:sale_id>/share-whatsapp", methods=["GET", "POST"])
@tenant_required
def share_whatsapp(sale_id):
    from app import Sale, SaleItem

    sale = _sale_accessible_query(Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product), selectinload(Sale.client)), Sale).filter(Sale.id == sale_id).first_or_404()
    phone = (sale.client.whatsapp if getattr(sale, "client", None) else "") or (sale.client.phone if getattr(sale, "client", None) else "")

    if request.method == "POST":
        phone_input = (request.form.get("whatsapp_phone") or "").strip()
        return redirect(_build_whatsapp_link(sale, phone_input))

    ticket_url = _build_public_sale_ticket_url(sale.id)
    return render_template(
        "ventas/whatsapp_dialog.html",
        sale=sale,
        entered_phone=phone,
        message=_ticket_text_for_whatsapp(sale),
        pdf_url=ticket_url,
    )


@bp.route("/publico/<token>/ticket")
def public_ticket(token):
    from app import Sale, SaleItem

    sale_id = _sale_id_from_public_token(token)
    if not sale_id:
        abort(404)

    sale = Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)).filter(Sale.id == sale_id).first()
    if sale is None:
        abort(404)

    ticket_context = _ticket_context(sale)
    ticket_brand = ticket_context["ticket_name"]
    return render_template(
        "ventas/ticket.html",
        sale=sale,
        rows=_ticket_rows(sale),
        charge_rows=_ticket_charge_rows(sale),
        ticket_text=_ticket_text(sale, ticket_brand=ticket_brand),
        ticket_brand=ticket_brand,
        ticket_note=_ticket_note(sale, ticket_brand=ticket_brand),
        ticket_context=ticket_context,
        printer_settings=ticket_context["printer_settings"],
    )
