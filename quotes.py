"""Blueprint de presupuestos integrado al flujo de ventas."""

from __future__ import annotations

import json
import os
import re
import mimetypes
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from io import BytesIO
import smtplib

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from reportlab.lib.utils import ImageReader
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlalchemy.orm import selectinload
import qrcode

from app import tenant_required, utcnow
from stockarmobile.decorators import company_admin_required
from stockarmobile.enums import QuoteStatus
from stockarmobile.helpers.dates import local_day_bounds_utc_naive, local_today, parse_date_yyyy_mm_dd
from services.sales_calculation_service import calculate_sale_totals, to_decimal
from services.sales.discount_service import DiscountService
from services.promotion_service import PromotionEngine
from services.whatsapp_share_service import build_whatsapp_share_url
from services.quote_cleanup_service import QuoteCleanupService

bp = Blueprint("quotes", __name__)

QUOTE_STATUS_OPTIONS = [
    QuoteStatus.BORRADOR.value,
    QuoteStatus.ENVIADO.value,
    QuoteStatus.PENDIENTE.value,
    QuoteStatus.APROBADO.value,
    QuoteStatus.RECHAZADO.value,
    QuoteStatus.VENCIDO.value,
    QuoteStatus.CONVERTIDO.value,
    QuoteStatus.ANULADO.value,
]
QUOTE_PUBLIC_TOKEN_SALT = "quotes-public-share-v1"
QUOTE_PUBLIC_TOKEN_MAX_AGE_SECONDS = 60 * 60 * 24 * 30
PUBLIC_QUOTE_ACCEPTANCE_FIX_V2 = True


def _json_dict(raw_value):
    raw = (raw_value or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _company_quotes_enabled(company):
    if company is None:
        return False
    preferences = _json_dict(getattr(company, "preferences_json", None))
    return bool(preferences.get("quotes_module_enabled"))


def _quote_branch_stock(product, branch_id=None):
    from stockarmobile.branch_context import get_active_branch_id
    from stockarmobile.branch_inventory import available_stock
    effective_branch_id = branch_id or get_active_branch_id()
    return available_stock(product, effective_branch_id) if effective_branch_id is not None else float(product.stock or 0)


def _next_quote_number(company_id):
    try:
        from services.ai_agent.quote_creation_service import next_quote_number
    except ModuleNotFoundError as exc:
        if exc.name != "services.ai_agent.quote_creation_service":
            raise
        from app import Quote

        last_quote = Quote.query.filter(Quote.company_id == company_id).order_by(Quote.id.desc()).first()
        next_id = int(getattr(last_quote, "id", 0) or 0) + (0 if getattr(last_quote, "number", None) is None else 1)
        return f"P-{max(next_id, 1):06d}"

    return next_quote_number(company_id=company_id)


def _quote_permission(permission_key: str):
    role = (getattr(current_user, "role", None) or "").strip().lower()
    if role in {"admin", "superadmin"}:
        return True
    raw_permissions = (getattr(current_user, "permissions_json", None) or "").strip()
    if not raw_permissions:
        return False
    try:
        payload = json.loads(raw_permissions)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, list):
        return False
    normalized = {str(item).strip().lower() for item in payload if str(item).strip()}
    return permission_key in normalized


def _require_quotes_module():
    from app import Company

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first()
    return company


def _require_quote_permission(permission_key: str):
    # Presupuestos queda habilitado para todos los usuarios autenticados de empresa.
    return None


def _can_view_other_quotes():
    return _quote_permission("quotes_view_other_sellers")


def _can_modify_prices():
    return _quote_permission("quotes_modify_prices")


def _can_apply_discounts():
    return _quote_permission("quotes_apply_discounts")


def _can_anulate():
    return _quote_permission("quotes_anulate")


def _can_share_whatsapp():
    return _quote_permission("quotes_share_whatsapp")


def _can_send_email():
    return _quote_permission("quotes_email")


def _can_duplicate():
    return _quote_permission("quotes_duplicate")


def _can_download_pdf():
    return _quote_permission("quotes_download_pdf") or _quote_permission("quotes_print")


def _normalize_status(raw_status):
    status = (raw_status or "BORRADOR").strip().upper()
    return status if status in QUOTE_STATUS_OPTIONS else "BORRADOR"


def _parse_date(value):
    return parse_date_yyyy_mm_dd(value)


def _company_timezone_name():
    from app import Company

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first()
    return (getattr(company, "timezone", None) or "America/Argentina/Buenos_Aires").strip() or "America/Argentina/Buenos_Aires"


def _quote_filter_bounds(date_from, date_to):
    timezone_name = _company_timezone_name()
    start_utc = None
    end_utc = None
    parsed_from = _parse_date(date_from)
    parsed_to = _parse_date(date_to)

    if parsed_from is not None:
        start_utc, _ = local_day_bounds_utc_naive(parsed_from.date(), timezone_name)
    if parsed_to is not None:
        _, end_utc = local_day_bounds_utc_naive(parsed_to.date(), timezone_name)

    return start_utc, end_utc


def _parse_items(payload, *, client=None):
    from app import Product, db, scope_query_to_company
    from services.wholesale_pricing_service import is_wholesale_client, resolve_product_price, validate_wholesale_prices

    items = []
    total_lines = payload.get("items", [])
    if not isinstance(total_lines, list):
        return items

    product_ids = []
    for raw_item in total_lines:
        if not isinstance(raw_item, dict):
            continue
        try:
            product_id = int(raw_item.get("product_id") or raw_item.get("productId") or 0)
        except (TypeError, ValueError):
            product_id = 0
        if product_id > 0:
            product_ids.append(product_id)

    products = {}
    if product_ids:
        products = {
            product.id: product
            for product in scope_query_to_company(db.session.query(Product), Product)
            .filter(Product.id.in_(sorted(set(product_ids))))
            .all()
        }

    can_modify_prices = _can_modify_prices()
    can_apply_discounts = _can_apply_discounts()
    for raw_item in total_lines:
        if not isinstance(raw_item, dict):
            continue
        try:
            quantity = to_decimal(raw_item.get("quantity"))
            unit_price = to_decimal(raw_item.get("unit_price") or raw_item.get("price"))
            discount = to_decimal(raw_item.get("discount"))
            product_id = int(raw_item.get("product_id") or raw_item.get("productId") or 0)
        except (TypeError, ValueError):
            raise ValueError("Hay una línea de presupuesto inválida.")
        if quantity <= 0:
            raise ValueError("La cantidad debe ser mayor a cero.")
        if unit_price < 0 or discount < 0:
            raise ValueError("Los importes del presupuesto no pueden ser negativos.")
        if discount > unit_price * quantity:
            raise ValueError("El descuento por línea supera el importe disponible.")

        product = products.get(product_id)
        description = (raw_item.get("description") or raw_item.get("name") or (product.name if product else "")).strip()
        if not description:
            raise ValueError("Cada línea debe tener una descripción.")

        price_source = "minorista"
        price_list_id = None
        wholesale_discount_percent = None
        wholesale_reference_price = None
        if product is not None:
            resolution = resolve_product_price(
                company_id=getattr(current_user, "company_id", None),
                product=product,
                quantity=quantity,
                client=client,
            )
            if resolution["source"] == "mayorista":
                explicitly_manual = can_modify_prices and str(raw_item.get("price_source") or "").strip().lower() == "manual"
                if explicitly_manual and not can_apply_discounts:
                    raise ValueError("No tenés permiso para aplicar descuentos manuales en presupuestos.")
                is_list_price = unit_price == resolution["price"]
                is_unmodified_retail_default = unit_price == to_decimal(product.price)
                if explicitly_manual:
                    price_source = "manual"
                elif not can_modify_prices or is_list_price or is_unmodified_retail_default:
                    unit_price = resolution["price"]
                    discount = Decimal("0.00")
                    price_source = "mayorista"
                    price_list_id = resolution["price_list_id"]
                    wholesale_discount_percent = resolution.get("discount_percent")
                    if wholesale_discount_percent is not None:
                        wholesale_reference_price = to_decimal(product.price).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                else:
                    price_source = "manual"
            elif is_wholesale_client(client):
                explicitly_manual = (
                    can_modify_prices
                    and str(raw_item.get("price_source") or "").strip().lower() == "manual"
                )
                if explicitly_manual and not can_apply_discounts:
                    raise ValueError("No tenés permiso para aplicar descuentos manuales en presupuestos.")
                if explicitly_manual:
                    price_source = "manual"
                else:
                    validate_wholesale_prices(
                        [{
                            "product": product,
                            "quantity": quantity,
                            "price_source": resolution["source"],
                            "price_resolution_reason": resolution.get("reason"),
                        }],
                        client=client,
                    )
            elif not can_modify_prices and unit_price != to_decimal(product.price):
                raise ValueError("No tenés permiso para modificar precios.")
            elif discount > 0 and not can_apply_discounts:
                raise ValueError("No tenés permiso para aplicar descuentos manuales en presupuestos.")
        elif not can_modify_prices:
            raise ValueError("No tenés permiso para cargar precios manuales.")

        gross = unit_price * quantity
        net = max(gross - discount, Decimal("0.00"))
        items.append(
            {
                "product": product,
                "product_id": product.id if product else None,
                "description": description,
                "quantity": float(quantity),
                "unit_price": unit_price,
                "discount": discount,
                "subtotal": net,
                "price_source": price_source,
                "price_list_id": price_list_id,
                "wholesale_discount_percent": wholesale_discount_percent,
                "wholesale_reference_price": wholesale_reference_price,
            }
        )

    return items


def _quote_totals(items, *, general_discount=0, surcharge=0):
    line_payload = [
        {"price": item["unit_price"], "quantity": item["quantity"], "line_discount": item["discount"]}
        for item in items
    ]
    totals = calculate_sale_totals(line_payload, general_discount=general_discount, surcharge=surcharge)
    return totals


def _quote_customer_name(quote):
    delivery = getattr(quote, "delivery", None)
    recipient_name = (getattr(delivery, "recipient_name", None) or "").strip() if delivery is not None else ""
    if recipient_name:
        return recipient_name
    if getattr(quote, "client", None) is not None:
        return quote.client.name
    raw_name = (getattr(quote, "consumer_name", None) or "").strip()
    return raw_name or "Consumidor final"


def _plain_whatsapp_text(value, *, max_length=500):
    text = " ".join(str(value or "").split())
    if max_length and len(text) > max_length:
        return f"{text[: max_length - 3].rstrip()}..."
    return text


def _quote_client_whatsapp_phone(quote):
    client = getattr(quote, "client", None)
    if client is None:
        return ""
    return (getattr(client, "whatsapp", None) or getattr(client, "phone", None) or "").strip()


def _quote_missing_whatsapp_phone_message(quote):
    if getattr(quote, "client", None) is None:
        return "El presupuesto no tiene un cliente asociado con teléfono/WhatsApp. Seleccioná un cliente y cargá su teléfono antes de enviarlo por WhatsApp."
    return "El cliente del presupuesto no tiene teléfono/WhatsApp registrado. Cargá el teléfono del cliente antes de enviarlo por WhatsApp."


def _company_whatsapp_digits(company):
    """Return the company's configured WhatsApp number in wa.me-compatible digits."""
    raw_number = str(getattr(company, "whatsapp", None) or "").strip()
    return re.sub(r"\D+", "", raw_number)


def _quote_number(quote):
    return quote.number or f"P-{quote.id:06d}"


# Este texto identifica internamente los pedidos creados por el Vendedor IA.
# Se conserva en la base porque otros flujos lo usan para clasificar el origen;
# al mostrar el presupuesto se traduce al nombre de la empresa contratante.
AI_VENDOR_ORDER_OBSERVATION = "Pedido generado por el Vendedor 24 hs de StockARmobile."


def _quote_observations_for_display(quote, company=None):
    """Present the internal AI-order marker with the contracting business name."""
    observations = str(getattr(quote, "observations", None) or "").strip()
    if not observations:
        return ""
    if observations != AI_VENDOR_ORDER_OBSERVATION:
        return observations

    if company is None:
        company = getattr(quote, "company", None)
    business_name = str(getattr(company, "name", None) or "").strip()
    if not business_name:
        return observations
    return f"Pedido generado por el Vendedor 24 hs de {business_name}."


def _quote_charge_snapshot(quote):
    """Return the immutable checkout charge snapshot stored on the quote, if any."""
    raw = getattr(quote, "charges_json", None)
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


def _quote_cart_prefill_item(quote_item, product, *, quantity=None):
    """Build a POS cart line without dropping the saved wholesale price snapshot."""
    quantity_value = to_decimal(
        quantity if quantity is not None else getattr(quote_item, "quantity", 0)
    )
    unit_price = to_decimal(getattr(quote_item, "unit_price", 0)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    price_source = str(getattr(quote_item, "price_source", None) or "minorista").strip().lower()
    price_list_id = getattr(quote_item, "price_list_id", None)
    percent_raw = getattr(quote_item, "wholesale_discount_percent", None)
    reference_raw = getattr(quote_item, "wholesale_reference_price", None)
    percent = to_decimal(percent_raw) if percent_raw not in (None, "") else None
    reference_price = (
        to_decimal(reference_raw).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if reference_raw not in (None, "")
        else None
    )
    if price_source == "mayorista" and reference_price is None:
        reference_price = to_decimal(getattr(product, "price", 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    retail_price = (
        reference_price
        if price_source == "mayorista" and reference_price is not None
        else to_decimal(getattr(product, "price", 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    )
    wholesale_saving = Decimal("0.00")
    if (
        price_source == "mayorista"
        and percent is not None
        and reference_price is not None
        and percent > 0
        and reference_price > unit_price
        and quantity_value > 0
    ):
        wholesale_saving = ((reference_price - unit_price) * quantity_value).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    return {
        "productId": int(product.id),
        "name": str(getattr(quote_item, "description", None) or getattr(product, "name", None) or "Producto"),
        "price": float(unit_price),
        "retailPrice": float(retail_price),
        "priceSource": price_source,
        "priceListId": int(price_list_id) if price_list_id not in (None, "") else None,
        "priceListName": "",
        "wholesaleDiscountPercent": float(percent) if percent is not None else None,
        "wholesaleReferencePrice": float(reference_price) if reference_price is not None else None,
        "wholesaleDiscountAmount": float(wholesale_saving),
        "quantity": float(quantity_value),
        "stock": max(_quote_branch_stock(product, getattr(getattr(quote_item, "quote", None), "branch_id", None)), 0.0),
        "barcode": str(getattr(product, "barcode", None) or "")[:80],
        "unitMeasure": str(getattr(product, "unit_measure", None) or "u")[:20],
    }


def _quote_charge_display_rows(quote):
    rows = []
    for charge in _quote_charge_snapshot(quote):
        if not isinstance(charge, dict):
            continue
        try:
            amount = to_decimal(charge.get("amount") or 0)
        except (TypeError, ValueError):
            amount = Decimal("0.00")
        if amount <= 0:
            continue
        name = str(charge.get("name") or "Cargo").strip()[:120]
        charge_type = str(charge.get("type") or "").strip().lower()
        value = charge.get("value")
        if charge_type == "percentage" and value not in (None, ""):
            try:
                value_text = f"{to_decimal(value):.2f}".rstrip("0").rstrip(".")
            except (TypeError, ValueError):
                value_text = str(value)
            label = f"{name} {value_text}%"
        else:
            label = name
        rows.append({"label": label, "amount": amount})
    return rows


def _quote_money(value, currency="ARS"):
    return f"{currency or 'ARS'} {float(value or 0):.2f}"


def _quote_quantity(value):
    quantity = float(value or 0)
    if quantity.is_integer():
        return str(int(quantity))
    return f"{quantity:.3f}".rstrip("0").rstrip(".")


def _build_quote_whatsapp_message(quote, company):
    currency = quote.currency or getattr(company, "currency", None) or "ARS"
    lines = [
        f"Hola {_plain_whatsapp_text(_quote_customer_name(quote), max_length=160)}.",
        "",
        f"Te enviamos el presupuesto {_quote_number(quote)}.",
        f"Fecha: {quote.date.strftime('%d/%m/%Y') if quote.date else '-'}",
        f"Cliente: {_plain_whatsapp_text(_quote_customer_name(quote), max_length=160)}",
        "",
        "Productos/servicios:",
    ]

    sorted_items = sorted(getattr(quote, "items", []) or [], key=lambda item: (item.sort_order or 0, item.id or 0))
    for item in sorted_items:
        line = (
            f"- {_plain_whatsapp_text(item.description, max_length=180)} | "
            f"Cant: {_quote_quantity(item.quantity)} | "
            f"Precio: {_quote_money(item.unit_price, currency)}"
        )
        wholesale_info = _quote_wholesale_discount_info(item)
        if wholesale_info:
            line += (
                f" | Descuento mayorista {wholesale_info['percent']:.2f}%"
                f" (ahorro {_quote_money(wholesale_info['amount'], currency)}, ya incluido)"
            )
        if float(item.discount or 0) > 0:
            line += f" | Desc. adicional: {_quote_money(item.discount, currency)}"
        line += f" | Subtotal: {_quote_money(item.subtotal, currency)}"
        lines.append(line)

    lines.extend(
        [
            "",
            f"Subtotal: {_quote_money(quote.subtotal, currency)}",
        ]
    )
    wholesale_savings = _quote_wholesale_savings(quote)
    if wholesale_savings > 0:
        lines.append(
            f"Ahorro mayorista ya incluido en los precios unitarios: {_quote_money(wholesale_savings, currency)}"
        )
    if float(quote.discount or 0) > 0:
        discount_label = "Descuento adicional" if wholesale_savings > 0 else "Descuento"
        lines.append(f"{discount_label}: -{_quote_money(quote.discount, currency)}")
        if quote.discount_reason:
            reason_label = "Motivo descuento adicional" if wholesale_savings > 0 else "Motivo descuento"
            lines.append(f"{reason_label}: {_plain_whatsapp_text(quote.discount_reason, max_length=180)}")
    charge_rows = _quote_charge_display_rows(quote)
    if charge_rows:
        for charge in charge_rows:
            lines.append(f"{charge['label']}: {_quote_money(charge['amount'], currency)}")
    else:
        if float(quote.surcharge or 0) > 0:
            lines.append(f"Recargo: {_quote_money(quote.surcharge, currency)}")
            if quote.surcharge_reason:
                lines.append(f"Motivo recargo: {_plain_whatsapp_text(quote.surcharge_reason, max_length=180)}")
        if float(quote.tax or 0) > 0:
            lines.append(f"Impuestos: {_quote_money(quote.tax, currency)}")
    lines.append(f"Total: {_quote_money(quote.total_amount, currency)}")

    if quote.commercial_conditions:
        lines.extend(["", f"Condiciones comerciales: {_plain_whatsapp_text(quote.commercial_conditions, max_length=500)}"])
    display_observations = _quote_observations_for_display(quote, company=company)
    if display_observations:
        lines.extend(["", f"Observaciones: {_plain_whatsapp_text(display_observations, max_length=500)}"])

    if company is not None:
        company_lines = [f"Comercio: {_plain_whatsapp_text(getattr(company, 'name', None) or 'StockArmobile', max_length=160)}"]
        if getattr(company, "tax_id", None):
            company_lines.append(f"CUIT: {_plain_whatsapp_text(company.tax_id, max_length=80)}")
        location = ", ".join(
            item
            for item in [
                _plain_whatsapp_text(getattr(company, "address", None), max_length=160),
                _plain_whatsapp_text(getattr(company, "city", None), max_length=120),
                _plain_whatsapp_text(getattr(company, "province", None), max_length=120),
            ]
            if item
        )
        if location:
            company_lines.append(f"Dirección: {location}")
        contact = " / ".join(
            item
            for item in [
                _plain_whatsapp_text(getattr(company, "phone", None), max_length=80),
                _plain_whatsapp_text(getattr(company, "whatsapp", None), max_length=80),
                _plain_whatsapp_text(getattr(company, "contact_email", None), max_length=160),
            ]
            if item
        )
        if contact:
            company_lines.append(f"Contacto: {contact}")
        lines.extend(["", *company_lines])

    return "\n".join(lines)


def _public_share_serializer():
    return URLSafeTimedSerializer(current_app.config.get("SECRET_KEY", "stockarmobile-dev-secret"))


def _build_public_quote_pdf_url(quote_id: int) -> str:
    token = _public_share_serializer().dumps({"quote_id": int(quote_id)}, salt=QUOTE_PUBLIC_TOKEN_SALT)
    return url_for("quotes.quote_public_pdf", token=token, _external=True)


def _build_public_quote_url(quote_id: int) -> str:
    token = _public_share_serializer().dumps({"quote_id": int(quote_id)}, salt=QUOTE_PUBLIC_TOKEN_SALT)
    return url_for("quotes.quote_public_view", token=token, _external=True)


def _build_public_quote_accept_url(quote_id: int) -> str:
    token = _public_share_serializer().dumps({"quote_id": int(quote_id)}, salt=QUOTE_PUBLIC_TOKEN_SALT)
    return url_for("quotes.quote_public_accept", token=token, _external=True)


def _quote_id_from_public_token(token: str) -> int | None:
    try:
        payload = _public_share_serializer().loads(
            token,
            salt=QUOTE_PUBLIC_TOKEN_SALT,
            max_age=QUOTE_PUBLIC_TOKEN_MAX_AGE_SECONDS,
        )
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict):
        return None
    quote_id = payload.get("quote_id")
    try:
        return int(quote_id)
    except (TypeError, ValueError):
        return None


def _quote_from_form(*, quote=None):
    from app import Company, Quote, QuoteItem, Client, db, scope_query_to_company

    payload = request.form.to_dict(flat=True)
    client_id = payload.get("client_id") or None
    consumer_name = (payload.get("consumer_name") or "").strip()
    selected_client = None
    if client_id not in (None, ""):
        try:
            parsed_client_id = int(client_id)
        except (TypeError, ValueError):
            raise ValueError("Cliente inválido.")
        selected_client = scope_query_to_company(db.session.query(Client), Client).filter(
            Client.id == parsed_client_id, Client.active.is_(True)
        ).first()
        if selected_client is None:
            raise ValueError("El cliente seleccionado no pertenece a tu empresa.")

    items_raw = payload.get("items_json") or request.form.get("items_json") or "[]"
    try:
        parsed = json.loads(items_raw)
    except json.JSONDecodeError:
        raise ValueError("Los productos del presupuesto son inválidos.")
    parsed_items = _parse_items({"items": parsed}, client=selected_client)
    if not parsed_items:
        raise ValueError("Debes agregar al menos un producto al presupuesto.")

    promotion_results = []
    promotable_lines = [
        item for item in parsed_items
        if item.get("product") is not None and item.get("price_source") != "mayorista"
    ]
    if promotable_lines:
        _enriched, evaluated_promotions = PromotionEngine.apply_to_lines(
            company_id=getattr(current_user, "company_id", None),
            lines=promotable_lines,
        )
        for item, result in zip(promotable_lines, evaluated_promotions):
            selected_discount, promotion_wins = DiscountService.prefer_promotion_discount(
                item["discount"],
                result.discount,
            )
            item["discount"] = selected_discount
            if promotion_wins:
                item["promotion"] = result
                promotion_results.append(result)

    if selected_client is None:
        consumer_name = consumer_name[:160]
    else:
        consumer_name = None

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first()
    requested_seller_id = payload.get("seller_id") or getattr(current_user, "id", None)
    if _can_view_other_quotes() or getattr(current_user, "role", None) in {"admin", "superadmin"}:
        seller_id = requested_seller_id
    else:
        seller_id = getattr(current_user, "id", None)
    from stockarmobile.branch_context import get_active_branch_id
    branch_id = get_active_branch_id()
    expires_at = _parse_date(payload.get("expires_at") or payload.get("fecha_vencimiento"))
    if expires_at is None:
        expires_at = (utcnow() + timedelta(days=5)).replace(hour=23, minute=59, second=59, microsecond=0)

    general_discount = to_decimal(payload.get("discount") or payload.get("descuento") or 0)
    surcharge = to_decimal(payload.get("surcharge") or payload.get("recargo") or 0)
    discount_type = payload.get("discount_type")
    discount_value = payload.get("discount_value")
    discount_reason = payload.get("discount_reason")
    if discount_value not in (None, ""):
        try:
            parsed_discount_value = to_decimal(discount_value)
        except (TypeError, ValueError):
            raise ValueError("El descuento general no es válido.")
        if parsed_discount_value < 0:
            raise ValueError("El descuento general no puede ser negativo.")
        if parsed_discount_value > 0 and not _can_apply_discounts():
            raise ValueError("No tenés permiso para aplicar descuentos generales.")
        if str(discount_type or "").strip().lower() == "percentage" and parsed_discount_value > 100:
            raise ValueError("El descuento porcentual no puede superar el 100%.")
    if general_discount < 0:
        raise ValueError("El descuento general no puede ser negativo.")
    if general_discount > 0 and not _can_apply_discounts():
        raise ValueError("No tenés permiso para aplicar descuentos generales.")
    surcharge_type = payload.get("surcharge_type")
    surcharge_value = payload.get("surcharge_value")
    surcharge_reason = payload.get("surcharge_reason")
    line_payload = [{"price": item["unit_price"], "quantity": item["quantity"], "line_discount": item["discount"]} for item in parsed_items]
    totals = calculate_sale_totals(
        line_payload,
        general_discount=general_discount,
        surcharge=surcharge,
        discount_type=discount_type,
        discount_value=discount_value,
        discount_reason=discount_reason,
        surcharge_type=surcharge_type,
        surcharge_value=surcharge_value,
        surcharge_reason=surcharge_reason,
    )
    # El estado es una consecuencia del flujo backend. El navegador no puede
    # aprobar, convertir ni anular un presupuesto enviando un status arbitrario.
    if quote is None:
        status = "BORRADOR"
    else:
        current_status = (quote.status or "BORRADOR").strip().upper()
        status = current_status if current_status in QUOTE_STATUS_OPTIONS else "BORRADOR"
        if payload.get("submit_action") == "send" and current_status in {"BORRADOR", "PENDIENTE", "ENVIADO"}:
            status = "ENVIADO"

    if quote is None:
        quote = Quote(
            client_id=selected_client.id if selected_client else None,
            consumer_name=consumer_name,
            seller_id=int(seller_id) if seller_id not in (None, "") else getattr(current_user, "id", None),
            created_by_user_id=getattr(current_user, "id", None),
            company_id=getattr(current_user, "company_id", None),
            branch_id=int(branch_id) if branch_id not in (None, "") else None,
            currency=getattr(company, "currency", "ARS") or "ARS",
            date=utcnow(),
        )
        db.session.add(quote)
        db.session.flush()
        quote.number = quote.number or _next_quote_number(quote.company_id)

    quote.client_id = selected_client.id if selected_client else None
    quote.consumer_name = consumer_name
    quote.seller_id = int(seller_id) if seller_id not in (None, "") else getattr(current_user, "id", None)
    quote.branch_id = int(branch_id) if branch_id not in (None, "") else quote.branch_id
    quote.expires_at = expires_at
    quote.subtotal = totals["subtotal"]
    quote.discount = totals["line_discount_total"] + totals["general_discount"]
    quote.surcharge = totals["surcharge"]
    quote.discount_type = totals["discount_adjustment"]["type"]
    quote.discount_value = totals["discount_adjustment"]["value"]
    promotion_names = [
        result.promotion_name
        for result in promotion_results
        if result.promotion_name
    ]
    promotion_reason = (
        "Promoción: " + ", ".join(dict.fromkeys(promotion_names))
        if promotion_names
        else None
    )
    base_discount_reason = totals["discount_adjustment"]["reason"]
    if promotion_reason and base_discount_reason:
        quote.discount_reason = f"{base_discount_reason} | {promotion_reason}"
    else:
        quote.discount_reason = promotion_reason or base_discount_reason
    quote.surcharge_type = totals["surcharge_adjustment"]["type"]
    quote.surcharge_value = totals["surcharge_adjustment"]["value"]
    quote.surcharge_reason = totals["surcharge_adjustment"]["reason"]
    quote.tax = totals["tax"]
    quote.total_amount = totals["total"]
    quote.observations = (payload.get("observations") or payload.get("note") or "").strip() or None
    quote.commercial_conditions = (payload.get("commercial_conditions") or payload.get("condiciones_comerciales") or "").strip() or None
    quote.currency = (payload.get("currency") or getattr(company, "currency", None) or quote.currency or "ARS")[:10]
    quote.status = status

    QuoteItem.query.filter_by(quote_id=quote.id).delete()
    for position, (parsed_item, line) in enumerate(zip(parsed_items, totals["lines"]), start=1):
        product = parsed_item["product"]
        product_id = product.id if product else None
        quote_item = QuoteItem(
            quote_id=quote.id,
            product_id=product_id,
            description=parsed_item["description"],
            quantity=float(line["quantity"]),
            unit_price=line["price"],
            discount=line["final_discount"],
            subtotal=line["line_total"],
            sort_order=position,
            price_source=parsed_item.get("price_source", "minorista"),
            price_list_id=parsed_item.get("price_list_id"),
            wholesale_discount_percent=parsed_item.get("wholesale_discount_percent"),
            wholesale_reference_price=parsed_item.get("wholesale_reference_price"),
        )
        db.session.add(quote_item)

    db.session.commit()
    return quote


def _quote_snapshot(quote):
    return {
        "quote": {
            "id": quote.id,
            "number": quote.number or f"P-{quote.id:06d}",
            "date": quote.date,
            "expires_at": quote.expires_at,
            "subtotal": float(quote.subtotal or 0),
            "discount": float(quote.discount or 0),
            "surcharge": float(quote.surcharge or 0),
            "tax": float(quote.tax or 0),
            "total_amount": float(quote.total_amount or 0),
            "observations": quote.observations,
            "status": quote.status,
            "converted_sale_id": quote.converted_sale_id,
            "consumer_name": quote.consumer_name,
        },
        "items": [
            {
                "product_id": item.product_id,
                "description": item.description,
                "quantity": float(item.quantity or 0),
                "unit_price": float(item.unit_price or 0),
                "discount": float(item.discount or 0),
                "subtotal": float(item.subtotal or 0),
                "price_source": getattr(item, "price_source", None) or "minorista",
                "price_list_id": getattr(item, "price_list_id", None),
                "wholesale_discount_percent": float(item.wholesale_discount_percent) if getattr(item, "wholesale_discount_percent", None) is not None else None,
                "wholesale_reference_price": float(item.wholesale_reference_price) if getattr(item, "wholesale_reference_price", None) is not None else None,
            }
            for item in quote.items
        ],
    }

def _duplicate_commercial_quote(original):
    """Create a new draft using only commercial content from a quote."""
    from app import Quote

    return Quote(
        client_id=original.client_id,
        consumer_name=original.consumer_name,
        seller_id=original.seller_id,
        company_id=original.company_id,
        branch_id=original.branch_id,
        expires_at=(utcnow() + timedelta(days=5)).replace(hour=23, minute=59, second=59, microsecond=0),
        subtotal=original.subtotal,
        discount=original.discount,
        surcharge=original.surcharge,
        discount_type=original.discount_type,
        discount_value=original.discount_value,
        discount_reason=original.discount_reason,
        surcharge_type=original.surcharge_type,
        surcharge_value=original.surcharge_value,
        surcharge_reason=original.surcharge_reason,
        tax=original.tax,
        total_amount=original.total_amount,
        observations=original.observations,
        commercial_conditions=original.commercial_conditions,
        currency=original.currency,
        status=QuoteStatus.BORRADOR.value,
        date=utcnow(),
        created_by_user_id=getattr(current_user, "id", None),
    )



def _quote_wholesale_discount_info(item):
    """Return a stored, or safely inferred legacy, wholesale discount snapshot.

    Old quote lines predate the discount snapshot columns. For those lines only,
    infer the current rule when its computed price exactly matches the saved unit
    price; otherwise do not guess a historical discount.
    """
    try:
        quantity = Decimal(str(getattr(item, "quantity", 0) or 0))
        unit_price = Decimal(str(getattr(item, "unit_price", 0) or 0)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        percent_raw = getattr(item, "wholesale_discount_percent", None)
        reference_raw = getattr(item, "wholesale_reference_price", None)
        percent = Decimal(str(percent_raw)) if percent_raw not in (None, "") else None
        reference_price = Decimal(str(reference_raw)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ) if reference_raw not in (None, "") else None
    except (InvalidOperation, TypeError, ValueError, NameError):
        return None

    if percent is None or reference_price is None:
        if (
            str(getattr(item, "price_source", "") or "").strip().lower() != "mayorista"
            or not getattr(item, "price_list_id", None)
            or not getattr(item, "product_id", None)
            or quantity <= 0
        ):
            return None
        product = getattr(item, "product", None)
        if product is None:
            return None
        try:
            from wholesale_pricing import PriceListItem

            query = PriceListItem.query.filter(
                PriceListItem.price_list_id == int(item.price_list_id),
                PriceListItem.product_id == int(item.product_id),
                PriceListItem.active.is_(True),
                PriceListItem.min_quantity <= quantity,
            )
            quote = getattr(item, "quote", None)
            if getattr(quote, "company_id", None) is not None:
                query = query.filter(PriceListItem.company_id == int(quote.company_id))
            rule = query.order_by(
                PriceListItem.min_quantity.desc(), PriceListItem.id.desc()
            ).first()
            if rule is None or getattr(rule, "discount_percent", None) is None:
                return None
            percent = Decimal(str(rule.discount_percent))
            reference_price = Decimal(str(getattr(product, "price", 0) or 0)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            calculated = (
                reference_price * (Decimal("100") - percent) / Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if calculated != unit_price:
                return None
        except Exception:
            return None

    if (
        percent is None or not percent.is_finite()
        or percent <= 0 or percent >= Decimal("100")
        or reference_price is None or reference_price <= unit_price
        or quantity <= 0
    ):
        return None
    unit_saving = (reference_price - unit_price).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    amount = (unit_saving * quantity).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if amount <= 0:
        return None
    return {
        "percent": percent,
        "reference_price": reference_price,
        "unit_saving": unit_saving,
        "amount": amount,
    }


def _quote_wholesale_savings(quote):
    return sum(
        (
            info["amount"]
            for item in (getattr(quote, "items", []) or [])
            if (info := _quote_wholesale_discount_info(item)) is not None
        ),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _quote_rows(quote):
    rows = []
    for item in quote.items:
        wholesale_info = _quote_wholesale_discount_info(item)
        rows.append(
            {
                "item_id": int(item.id) if getattr(item, "id", None) is not None else None,
                "name": item.description,
                "quantity": float(item.quantity or 0),
                "price": float(item.unit_price or 0),
                "discount": float(item.discount or 0),
                "total": float(item.subtotal or 0),
                "price_source": getattr(item, "price_source", None) or "minorista",
                "wholesale_discount_percent": float(wholesale_info["percent"]) if wholesale_info else None,
                "wholesale_reference_price": float(wholesale_info["reference_price"]) if wholesale_info else None,
                "wholesale_discount_amount": float(wholesale_info["amount"]) if wholesale_info else 0.0,
            }
        )
    return rows


def _quote_form_items(quote):
    return [
        {
            "product_id": item.product_id,
            "description": item.description,
            "quantity": float(item.quantity or 0),
            "unit_price": float(item.unit_price or 0),
            "discount": float(item.discount or 0),
            "price_source": getattr(item, "price_source", None) or "minorista",
            "price_list_id": getattr(item, "price_list_id", None),
            "wholesale_discount_percent": float(item.wholesale_discount_percent) if getattr(item, "wholesale_discount_percent", None) is not None else None,
            "wholesale_reference_price": float(item.wholesale_reference_price) if getattr(item, "wholesale_reference_price", None) is not None else None,
        }
        for item in quote.items
    ]


def _product_image_url(product):
    candidate = (
        getattr(product, "image", None)
        or getattr(product, "image_url", None)
        or getattr(product, "photo", None)
        or getattr(product, "photo_url", None)
        or ""
    )
    raw = str(candidate or "").strip()
    if not raw:
        return ""
    if raw.startswith("http://") or raw.startswith("https://") or raw.startswith("/"):
        return raw
    return url_for("static", filename=raw.lstrip("/"))


def _product_category_name(product):
    category_value = getattr(product, "category", None)
    if isinstance(category_value, str):
        return category_value
    return getattr(category_value, "name", None) or "Sin categoría"


def _build_product_catalog(products):
    from services.wholesale_pricing_service import product_price_catalog

    catalog = []
    price_tiers = product_price_catalog(
        company_id=getattr(current_user, "company_id", None),
        product_ids=[product.id for product in products],
    )
    for product in products:
        category = _product_category_name(product)
        brand = str(getattr(product, "brand", None) or getattr(product, "brand_name", None) or "").strip()
        supplier = str(
            getattr(product, "supplier_name", None)
            or getattr(getattr(product, "supplier", None), "name", None)
            or ""
        ).strip()
        description = str(getattr(product, "description", None) or "").strip()
        code = str(getattr(product, "barcode", None) or getattr(product, "sku", None) or "").strip()
        name = str(getattr(product, "name", None) or "Producto").strip()

        search_blob = " ".join(
            [
                name,
                code,
                category,
                brand,
                supplier,
                description,
            ]
        ).lower()

        catalog.append(
            {
                "id": int(product.id),
                "name": name,
                "category": category,
                "barcode": code,
                "stock": _quote_branch_stock(product),
                "price": float(getattr(product, "price", 0) or 0),
                "price_lists": price_tiers.get(int(product.id), {}),
                "discount": float(getattr(product, "discount", 0) or 0),
                "brand": brand,
                "supplier": supplier,
                "description": description,
                "image": _product_image_url(product),
                "cost": float(getattr(product, "cost_price", 0) or getattr(product, "cost", 0) or 0),
                "search": search_blob,
            }
        )
    return catalog


def _build_client_catalog(clients, *, sales_history):
    payload = []
    for client in clients:
        history = sales_history.get(int(client.id), {"count": 0, "total": 0.0, "last": ""})
        payload.append(
            {
                "id": int(client.id),
                "name": str(getattr(client, "name", None) or "").strip(),
                "commercial_condition": str(
                    getattr(client, "commercial_condition", None)
                    or getattr(client, "payment_terms", None)
                    or ""
                ).strip(),
                "price_list": str(getattr(client, "price_list", None) or "").strip(),
                "price_list_id": int(getattr(client, "price_list_id", 0) or 0) or None,
                "customer_type": str(getattr(client, "customer_type", "minorista") or "minorista"),
                "usual_discount": float(getattr(client, "usual_discount", 0) or 0),
                "address": str(getattr(client, "address", None) or "").strip(),
                "observations": str(getattr(client, "notes", None) or getattr(client, "observations", None) or "").strip(),
                "purchase_count": int(history.get("count", 0) or 0),
                "purchase_total": float(history.get("total", 0) or 0),
                "last_purchase": str(history.get("last", "") or ""),
            }
        )
    return payload


def _resolve_static_image_path(raw_path):
    """Resuelve un path de imagen (relativo a /static/, relativo al static_folder,
    o absoluto) a una ruta de archivo real en disco, sin tocar URLs externas."""
    candidate = (raw_path or "").strip()
    if not candidate or candidate.startswith(("http://", "https://")):
        return None
    if candidate.startswith("/static/"):
        candidate = os.path.join(current_app.static_folder or "", candidate[len("/static/"):])
    elif not os.path.isabs(candidate):
        candidate = os.path.join(current_app.static_folder or "", candidate)
    return candidate if os.path.exists(candidate) else None


def _company_logo_bytes(company):
    payload = getattr(company, "logo_data", None) if company is not None else None
    mime_type = (getattr(company, "logo_mime_type", None) or "").strip() if company is not None else ""
    if payload:
        return payload, mime_type or "image/png"

    raw_path = (getattr(company, "logo", None) or "").strip() if company is not None else ""
    local_path = _resolve_static_image_path(raw_path)
    if local_path:
        try:
            with open(local_path, "rb") as handle:
                return handle.read(), mimetypes.guess_type(local_path)[0] or "image/png"
        except OSError:
            pass
    return None, None


def _quote_pdf_response(quote, *, as_attachment=False):
    from app import Company

    company = Company.query.filter_by(id=quote.company_id).first()
    display_observations = _quote_observations_for_display(quote, company=company)
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    top_margin = height - 36
    pdf.setTitle(f"Presupuesto {quote.number or quote.id}")

    # Logo propio de la empresa (si lo cargó). NO se reemplaza por el de StockArmobile:
    # si la empresa no tiene logo, el encabezado simplemente usa su nombre como texto.
    company_logo_bytes, company_logo_mime = _company_logo_bytes(company)
    if company_logo_bytes:
        try:
            # Keep logo near the top edge so it does not look sunken in PDF previews.
            pdf.drawImage(
                ImageReader(BytesIO(company_logo_bytes)),
                40,
                top_margin - 24,
                width=64,
                height=40,
                preserveAspectRatio=True,
                mask="auto",
            )
        except Exception:
            pass
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(118, top_margin, (company.name if company else "StockArmobile") + " - Presupuesto")
    pdf.setFont("Helvetica", 11)
    pdf.drawString(40, top_margin - 26, f"Numero: {quote.number or f'P-{quote.id:06d}'}")
    pdf.drawString(40, top_margin - 40, f"Fecha: {quote.date.strftime('%d/%m/%Y %H:%M') if quote.date else ''}")
    pdf.drawString(40, top_margin - 54, f"Validez: {quote.expires_at.strftime('%d/%m/%Y') if quote.expires_at else ''}")
    pdf.drawString(40, top_margin - 68, f"Estado: {quote.status}")
    pdf.drawString(40, top_margin - 82, f"Cliente: {_quote_customer_name(quote)}")
    if quote.commercial_conditions:
        pdf.drawString(40, top_margin - 96, f"Condiciones: {(quote.commercial_conditions or '')[:90]}")

    pdf.line(40, top_margin - 104, width - 40, top_margin - 104)
    y = top_margin - 122
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(40, y, "Producto")
    pdf.drawString(260, y, "Cant.")
    pdf.drawString(310, y, "Precio")
    pdf.drawString(380, y, "Subtotal")
    y -= 12
    pdf.setFont("Helvetica", 10)
    for item in quote.items:
        if y < 100:
            pdf.showPage()
            y = height - 45
            pdf.setFont("Helvetica", 9)
        pdf.drawString(40, y, (item.description or "")[:48])
        pdf.drawRightString(295, y, f"{float(item.quantity or 0):.3g}")
        pdf.drawRightString(360, y, f"${float(item.unit_price or 0):.2f}")
        pdf.drawRightString(470, y, f"${float(item.subtotal or 0):.2f}")
        y -= 14
        wholesale_info = _quote_wholesale_discount_info(item)
        if wholesale_info:
            if y < 90:
                pdf.showPage()
                y = height - 45
            pdf.setFont("Helvetica", 8)
            description = (
                f"Precio minorista ref. ${float(wholesale_info['reference_price']):.2f} | "
                f"Descuento mayorista {float(wholesale_info['percent']):.2f}% | "
                f"Ahorro ${float(wholesale_info['amount']):.2f} (ya incluido)"
            )
            pdf.drawString(48, y, description[:105])
            pdf.setFont("Helvetica", 10)
            y -= 12

    y -= 8
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawRightString(470, y, f"Subtotal: ${float(quote.subtotal or 0):.2f}")
    y -= 14
    wholesale_savings = _quote_wholesale_savings(quote)
    if wholesale_savings > 0:
        pdf.setFont("Helvetica", 9)
        pdf.drawRightString(470, y, f"Ahorro mayorista ya incluido: ${float(wholesale_savings):.2f}")
        y -= 14
    discount_label = f"{float(quote.discount_value):.2f}%" if quote.discount_type == "percentage" and quote.discount_value is not None else f"-${float(quote.discount or 0):.2f}"
    discount_caption = "Descuento adicional" if wholesale_savings > 0 else "Descuento"
    pdf.drawRightString(470, y, f"{discount_caption}: {discount_label}")
    y -= 14
    if quote.discount_type == "percentage":
        pdf.drawRightString(470, y, f"Descuento aplicado: -${float(quote.discount or 0):.2f}")
        y -= 14
    if quote.discount_reason:
        pdf.drawRightString(470, y, f"Motivo descuento: {quote.discount_reason[:80]}")
        y -= 14
    charge_rows = _quote_charge_display_rows(quote)
    if charge_rows:
        for charge in charge_rows:
            pdf.drawRightString(470, y, f"{charge['label']}: ${float(charge['amount']):.2f}")
            y -= 14
    else:
        surcharge_label = f"{float(quote.surcharge_value):.2f}%" if quote.surcharge_type == "percentage" and quote.surcharge_value is not None else f"${float(quote.surcharge or 0):.2f}"
        pdf.drawRightString(470, y, f"Recargo: {surcharge_label}")
        y -= 14
        if quote.surcharge_type == "percentage":
            pdf.drawRightString(470, y, f"Recargo aplicado: ${float(quote.surcharge or 0):.2f}")
            y -= 14
        if quote.surcharge_reason:
            pdf.drawRightString(470, y, f"Motivo recargo: {quote.surcharge_reason[:80]}")
            y -= 14
        pdf.drawRightString(470, y, f"Impuestos: ${float(quote.tax or 0):.2f}")
        y -= 14
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawRightString(470, y, f"Total: ${float(quote.total_amount or 0):.2f}")
    y -= 22
    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, y, f"Moneda: {quote.currency or getattr(company, 'currency', 'ARS')}")
    y -= 18
    pdf.drawString(40, y, f"Creado por: {quote.created_by_user.name if quote.created_by_user else ''}")
    y -= 18
    pdf.drawString(40, y, f"Vendedor: {quote.seller.name if quote.seller else ''}")
    if display_observations:
        y -= 28
        pdf.setFont("Helvetica", 10)
        pdf.drawString(40, y, "Observaciones:")
        text = pdf.beginText(40, y - 12)
        for line in display_observations.splitlines():
            text.textLine(line[:95])
        pdf.drawText(text)
    if quote.commercial_conditions:
        y -= 52
        pdf.setFont("Helvetica", 10)
        pdf.drawString(40, y, "Condiciones comerciales:")
        text = pdf.beginText(40, y - 12)
        for line in (quote.commercial_conditions or "").splitlines():
            text.textLine(line[:95])
        pdf.drawText(text)
    qr_value = url_for("quotes.view_quote", quote_id=quote.id, _external=True)
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=4, border=1)
    qr.add_data(qr_value)
    qr.make(fit=True)
    qr_image = qr.make_image(fill_color="black", back_color="white")
    qr_buffer = BytesIO()
    qr_image.save(qr_buffer, format="PNG")
    qr_buffer.seek(0)
    try:
        pdf.drawImage(ImageReader(qr_buffer), width - 110, 35, width=70, height=70, preserveAspectRatio=True, mask='auto')
        pdf.setFont("Helvetica", 7)
        pdf.drawString(width - 110, 28, "Escaneá para ver el presupuesto")
    except Exception:
        pass

    # Marca de plataforma: siempre visible, sin importar si la empresa tiene logo propio.
    stockarmobile_logo_path = _resolve_static_image_path(
        os.path.join("images", "branding", "logo.png")
    )
    if stockarmobile_logo_path:
        try:
            pdf.drawImage(ImageReader(stockarmobile_logo_path), 40, 46, width=20, height=14, preserveAspectRatio=True, mask='auto')
        except Exception:
            pass
    pdf.setFont("Helvetica", 8)
    pdf.drawString(64, 50, "Powered by StockArmobile")

    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, 35, "Firma: ______________________________")
    pdf.save()
    buffer.seek(0)
    return send_file(buffer, mimetype="application/pdf", as_attachment=as_attachment, download_name=f"presupuesto_{quote.id}.pdf")


def _quote_lookup(quote_id):
    from app import Quote, QuoteItem, scope_query_to_company
    from stockarmobile.branch_context import get_active_branch_id

    query = scope_query_to_company(
        Quote.query.options(
            selectinload(Quote.client),
            selectinload(Quote.seller),
            selectinload(Quote.items).selectinload(QuoteItem.product),
            selectinload(Quote.converted_sale),
        ),
        Quote,
    )
    active_branch_id = get_active_branch_id()
    if active_branch_id is not None:
        query = query.filter(Quote.branch_id == active_branch_id)
    return query.filter(Quote.id == quote_id).first_or_404()


def _expire_quotes(company_id):
    from app import Quote, db, scope_query_to_company

    now = utcnow()
    active_statuses = {"BORRADOR", "ENVIADO", "PENDIENTE", "APROBADO"}
    quotes_to_expire = scope_query_to_company(
        Quote.query.filter(Quote.company_id == company_id, Quote.expires_at.isnot(None)),
        Quote,
    ).filter(Quote.expires_at < now, Quote.status.in_(active_statuses)).all()
    changed = False
    for quote in quotes_to_expire:
        quote.status = "VENCIDO"
        changed = True
    if changed:
        db.session.commit()


@bp.before_request
def _guard_module():
    if not current_user.is_authenticated:
        return None
    if current_user.role == "superadmin":
        return None
    company = _require_quotes_module()
    _expire_quotes(company.id)
    return None


def _require_owned_or_authorized(quote):
    if getattr(current_user, "role", None) in {"admin", "superadmin"}:
        return
    if quote.seller_id == getattr(current_user, "id", None):
        return
    if _can_view_other_quotes():
        return
    abort(403)


@bp.route("/")
@bp.route("/historial")
@tenant_required
@login_required
def index():
    from app import Client, Quote, QuoteItem, Product, User, db, scope_query_to_company

    _require_quote_permission("quotes_view")
    search = (request.args.get("q") or request.args.get("search") or "").strip()
    product_search = (request.args.get("product") or "").strip()
    status = (request.args.get("status") or "").strip().upper()
    quick = (request.args.get("quick") or "").strip().lower()
    client_id = request.args.get("client_id", type=int)
    seller_id = request.args.get("seller_id", type=int)
    date_from = (request.args.get("from") or "").strip()
    date_to = (request.args.get("to") or "").strip()

    if quick in {"today", "week", "month", "year"}:
        today = local_today(_company_timezone_name())
        if quick == "today":
            date_from = date_to = today.isoformat()
        elif quick == "week":
            date_from = (today - timedelta(days=today.weekday())).isoformat()
            date_to = today.isoformat()
        elif quick == "month":
            date_from = today.replace(day=1).isoformat()
            date_to = today.isoformat()
        elif quick == "year":
            date_from = today.replace(month=1, day=1).isoformat()
            date_to = today.isoformat()

    if quick == "pending" and not status:
        status = "PENDIENTE"
    elif quick == "sent" and not status:
        status = "ENVIADO"
    elif quick == "approved" and not status:
        status = "APROBADO"
    elif quick == "rejected" and not status:
        status = "RECHAZADO"
    elif quick == "converted" and not status:
        status = "CONVERTIDO"
    elif quick == "expired" and not status:
        status = "VENCIDO"

    query = scope_query_to_company(
        Quote.query.options(selectinload(Quote.client), selectinload(Quote.seller), selectinload(Quote.items)),
        Quote,
    )
    from stockarmobile.branch_context import get_active_branch_id
    active_branch_id = get_active_branch_id()
    if active_branch_id is not None:
        query = query.filter(Quote.branch_id == active_branch_id)
    if getattr(current_user, "role", None) not in {"admin", "superadmin"} and not _can_view_other_quotes():
        query = query.filter(Quote.seller_id == getattr(current_user, "id", None))
    if search:
        like = f"%{search}%"
        query = query.filter((Quote.number.ilike(like)) | (Quote.observations.ilike(like)) | (Quote.status.ilike(like)))
    if status and status in QUOTE_STATUS_OPTIONS:
        query = query.filter(Quote.status == status)
    if client_id:
        query = query.filter(Quote.client_id == client_id)
    if seller_id:
        query = query.filter(Quote.seller_id == seller_id)
    if product_search:
        like = f"%{product_search}%"
        query = query.join(QuoteItem, QuoteItem.quote_id == Quote.id).outerjoin(Product, Product.id == QuoteItem.product_id).filter((QuoteItem.description.ilike(like)) | (Product.name.ilike(like)) | (Product.barcode.ilike(like))).distinct()
    date_start_utc, date_end_utc = _quote_filter_bounds(date_from, date_to)
    if date_start_utc is not None:
        query = query.filter(Quote.date >= date_start_utc)
    if date_end_utc is not None:
        query = query.filter(Quote.date < date_end_utc)

    quotes_rows = query.order_by(Quote.date.desc(), Quote.id.desc()).limit(100).all()
    clients = scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all()
    sellers = scope_query_to_company(User.query.filter(User.active.is_(True)), User).order_by(User.first_name.asc(), User.last_name.asc(), User.username.asc()).all()
    return render_template(
        "presupuestos/index.html",
        quotes=quotes_rows,
        clients=clients,
        sellers=sellers,
        statuses=QUOTE_STATUS_OPTIONS,
        search=search,
        selected_status=status,
        selected_quick=quick,
        selected_client_id=client_id,
        selected_seller_id=seller_id,
        date_from=date_from,
        date_to=date_to,
        product_search=product_search,
    )


@bp.get("/limpieza")
@company_admin_required
def quote_cleanup():
    company_id = getattr(current_user, "company_id", None)
    if not company_id:
        abort(403)
    older_than_days = max(1, min(request.args.get("days", 90, type=int), 3650))
    kind = (request.args.get("kind") or "all").strip().lower()
    preview = QuoteCleanupService.preview(
        company_id=int(company_id),
        older_than_days=older_than_days,
        kind=kind,
        limit=500,
    )
    return render_template(
        "presupuestos/limpieza.html",
        preview=preview,
        older_than_days=older_than_days,
        kind=preview["kind"],
    )


@bp.post("/limpieza/eliminar")
@company_admin_required
def quote_cleanup_delete():
    company_id = getattr(current_user, "company_id", None)
    if not company_id:
        abort(403)

    confirmation = (request.form.get("confirmation") or "").strip().upper()
    if confirmation != "BORRAR":
        flash("Escribí BORRAR para confirmar la limpieza.", "warning")
        return redirect(
            url_for(
                "quotes.quote_cleanup",
                days=request.form.get("days", "90"),
                kind=request.form.get("kind", "all"),
            )
        )

    older_than_days = max(1, min(request.form.get("days", 90, type=int), 3650))
    kind = (request.form.get("kind") or "all").strip().lower()
    result = QuoteCleanupService.delete_eligible(
        company_id=int(company_id),
        older_than_days=older_than_days,
        kind=kind,
        ip_address=request.remote_addr,
        limit=500,
    )
    flash(
        f"Se eliminaron {result.get('deleted_count', 0)} presupuestos. "
        f"Los registros protegidos por pagos, envíos o conversiones no se tocaron.",
        "success",
    )
    return redirect(url_for("quotes.quote_cleanup", days=older_than_days, kind=kind))


@bp.route("/nuevo", methods=["GET", "POST"])
@tenant_required
@login_required
def new_quote():
    from app import Client, Product, Sale, User, db, scope_query_to_company

    _require_quote_permission("quotes_create")
    if request.method == "POST":
        quote = _quote_from_form()
        from app import record_audit
        record_audit(action="quote_create", entity="quote", entity_id=quote.id, detail=f"Presupuesto creado {quote.number or quote.id}", ip_address=request.remote_addr)
        flash("Presupuesto guardado correctamente.", "success")
        current_app.logger.info("[quotes] presupuesto creado: quote_id=%s", quote.id)
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    products = scope_query_to_company(Product.query.filter_by(active=True), Product).order_by(Product.favorite.desc(), Product.name).all()
    clients = scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all()
    sellers = scope_query_to_company(User.query.filter(User.active.is_(True)), User).order_by(User.first_name.asc(), User.last_name.asc(), User.username.asc()).all()
    client_ids = [client.id for client in clients]
    sales_history = {}
    if client_ids:
        rows = (
            scope_query_to_company(db.session.query(Sale.client_id, db.func.count(Sale.id), db.func.coalesce(db.func.sum(Sale.total_amount), 0), db.func.max(Sale.date)), Sale)
            .filter(Sale.client_id.in_(client_ids))
            .group_by(Sale.client_id)
            .all()
        )
        for client_id, count, total_amount, last_date in rows:
            sales_history[int(client_id)] = {
                "count": int(count or 0),
                "total": float(total_amount or 0),
                "last": last_date.strftime("%Y-%m-%d") if last_date else "",
            }

    product_catalog = _build_product_catalog(products)
    client_catalog = _build_client_catalog(clients, sales_history=sales_history)
    default_expires_at = (utcnow() + timedelta(days=5)).strftime("%Y-%m-%d")
    return render_template(
        "presupuestos/form.html",
        quote=None,
        products=products,
        clients=clients,
        sellers=sellers,
        statuses=QUOTE_STATUS_OPTIONS,
        mode="new",
        initial_items=[],
        general_discount_value=0,
        default_expires_at=default_expires_at,
        product_catalog=product_catalog,
        client_catalog=client_catalog,
        can_modify_prices=_can_modify_prices(),
        can_apply_discounts=_can_apply_discounts(),
    )


@bp.route("/<int:quote_id>")
@tenant_required
@login_required
def view_quote(quote_id):
    from app import Company

    _require_quote_permission("quotes_view")
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    company = Company.query.filter_by(id=quote.company_id).first()
    from services.quote_pickup_service import pickup_rows_for_quote
    pickup_summary = pickup_rows_for_quote(quote)
    pickup_by_item = {row["item_id"]: row for row in pickup_summary["rows"]}
    rows = _quote_rows(quote)
    for row in rows:
        row.update(pickup_by_item.get(row.get("item_id"), {}))
    return render_template("presupuestos/view.html", quote=quote, rows=rows, pickup_summary=pickup_summary, statuses=QUOTE_STATUS_OPTIONS, company=company, charge_rows=_quote_charge_display_rows(quote), display_observations=_quote_observations_for_display(quote, company=company))


@bp.post("/<int:quote_id>/retirar-item")
@tenant_required
@login_required
def register_quote_item_pickup(quote_id):
    from app import db, record_audit
    from services.quote_pickup_service import register_item_pickup

    _require_quote_permission("quotes_view")
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    item_id = request.form.get("quote_item_id", type=int)
    quantity = request.form.get("quantity", type=str)
    note = request.form.get("note", type=str) or ""
    if not item_id:
        flash("Seleccioná un producto del presupuesto.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    try:
        event, status = register_item_pickup(
            company_id=int(quote.company_id), quote_id=int(quote.id),
            quote_item_id=item_id, quantity=quantity, actor_user_id=int(current_user.id), note=note,
        )
    except LookupError:
        abort(404)
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    record_audit(
        action="quote_item_pickup", entity="quote", entity_id=quote.id,
        detail=f"Retiro de {event.quantity} unidades del renglón #{item_id}; estado {status}",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Cantidad retirada registrada. El seguimiento se actualizó sin modificar la venta ni el stock.", "success")
    return redirect(url_for("quotes.view_quote", quote_id=quote.id))


@bp.route("/<int:quote_id>/editar", methods=["GET", "POST"])
@tenant_required
@login_required
def edit_quote(quote_id):
    from app import Client, Product, Sale, User, db, scope_query_to_company

    _require_quote_permission("quotes_edit")
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    if quote.converted_sale_id or (quote.status or "").strip().upper() in {
        "ENVIADO", "APROBADO", "RECHAZADO", "VENCIDO", "ANULADO", "CONVERTIDO",
    }:
        flash("Este presupuesto ya no se puede editar. Duplicalo para iniciar una nueva propuesta.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    if request.method == "POST":
        _quote_from_form(quote=quote)
        from app import record_audit
        record_audit(action="quote_update", entity="quote", entity_id=quote.id, detail=f"Presupuesto actualizado {quote.number or quote.id}", ip_address=request.remote_addr)
        flash("Presupuesto actualizado correctamente.", "success")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    products = scope_query_to_company(Product.query.filter_by(active=True), Product).order_by(Product.favorite.desc(), Product.name).all()
    clients = scope_query_to_company(Client.query.filter_by(active=True), Client).order_by(Client.name).all()
    sellers = scope_query_to_company(User.query.filter(User.active.is_(True)), User).order_by(User.first_name.asc(), User.last_name.asc(), User.username.asc()).all()
    client_ids = [client.id for client in clients]
    sales_history = {}
    if client_ids:
        rows = (
            scope_query_to_company(db.session.query(Sale.client_id, db.func.count(Sale.id), db.func.coalesce(db.func.sum(Sale.total_amount), 0), db.func.max(Sale.date)), Sale)
            .filter(Sale.client_id.in_(client_ids))
            .group_by(Sale.client_id)
            .all()
        )
        for client_id, count, total_amount, last_date in rows:
            sales_history[int(client_id)] = {
                "count": int(count or 0),
                "total": float(total_amount or 0),
                "last": last_date.strftime("%Y-%m-%d") if last_date else "",
            }

    product_catalog = _build_product_catalog(products)
    client_catalog = _build_client_catalog(clients, sales_history=sales_history)
    return render_template(
        "presupuestos/form.html",
        quote=quote,
        products=products,
        clients=clients,
        sellers=sellers,
        statuses=QUOTE_STATUS_OPTIONS,
        mode="edit",
        initial_items=_quote_form_items(quote),
        general_discount_value=max(float(quote.discount or 0) - sum(float(item.discount or 0) for item in quote.items), 0.0),
        default_expires_at="",
        product_catalog=product_catalog,
        client_catalog=client_catalog,
        can_modify_prices=_can_modify_prices(),
        can_apply_discounts=_can_apply_discounts(),
    )


@bp.route("/<int:quote_id>/duplicar", methods=["POST"])
@tenant_required
@login_required
def duplicate_quote(quote_id):
    _require_quote_permission("quotes_duplicate")
    original = _quote_lookup(quote_id)
    _require_owned_or_authorized(original)
    from app import QuoteItem, db

    duplicate = _duplicate_commercial_quote(original)
    db.session.add(duplicate)
    db.session.flush()
    duplicate.number = f"P-{duplicate.id:06d}"
    for item in original.items:
        db.session.add(
            QuoteItem(
                quote_id=duplicate.id,
                product_id=item.product_id,
                description=item.description,
                quantity=item.quantity,
                unit_price=item.unit_price,
                discount=item.discount,
                subtotal=item.subtotal,
                sort_order=item.sort_order,
                price_source=getattr(item, "price_source", None) or "minorista",
                price_list_id=getattr(item, "price_list_id", None),
                wholesale_discount_percent=getattr(item, "wholesale_discount_percent", None),
                wholesale_reference_price=getattr(item, "wholesale_reference_price", None),
            )
        )
    db.session.commit()
    from app import record_audit
    record_audit(action="quote_duplicate", entity="quote", entity_id=duplicate.id, detail=f"Duplicado desde {original.number or original.id}", ip_address=request.remote_addr)
    flash("Presupuesto duplicado.", "success")
    return redirect(url_for("quotes.edit_quote", quote_id=duplicate.id))


@bp.route("/<int:quote_id>/eliminar", methods=["POST"])
@tenant_required
@login_required
def delete_quote(quote_id):
    from app import Quote, db, scope_query_to_company

    _require_quote_permission("quotes_delete")
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    if quote.status == "CONVERTIDO" or quote.converted_sale_id:
        flash("No se puede eliminar un presupuesto convertido.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    protection_reason = QuoteCleanupService.protection_reason(company_id=int(quote.company_id or 0), quote=quote)
    if protection_reason in {"pago_aprobado", "pago_activo", "envio_pendiente"}:
        flash("No se puede eliminar este pedido porque todavía tiene un proceso de pago, envío o confirmación activo.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    db.session.delete(quote)
    db.session.commit()
    from app import record_audit
    record_audit(action="quote_delete", entity="quote", entity_id=quote.id, detail=f"Presupuesto eliminado {quote.number or quote.id}", ip_address=request.remote_addr)
    flash("Presupuesto eliminado.", "success")
    return redirect(url_for("quotes.index"))


@bp.route("/<int:quote_id>/anular", methods=["POST"])
@tenant_required
@login_required
def annul_quote(quote_id):
    from app import Quote, db, record_audit, scope_query_to_company

    _require_quote_permission("quotes_anulate")
    quote_query = scope_query_to_company(db.session.query(Quote), Quote)
    from stockarmobile.branch_context import get_active_branch_id
    active_branch_id = get_active_branch_id()
    if active_branch_id is not None:
        quote_query = quote_query.filter(Quote.branch_id == active_branch_id)
    quote = quote_query.filter(Quote.id == quote_id).first_or_404()
    _require_owned_or_authorized(quote)
    if quote.status == "CONVERTIDO":
        flash("No se puede anular un presupuesto convertido.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    quote.status = "ANULADO"
    db.session.commit()
    record_audit(action="quote_annul", entity="quote", entity_id=quote.id, detail=f"Presupuesto anulado {quote.number or quote.id}", ip_address=request.remote_addr)
    flash("Presupuesto anulado.", "success")
    return redirect(url_for("quotes.view_quote", quote_id=quote.id))


@bp.route("/<int:quote_id>/pdf")
@tenant_required
@login_required
def quote_pdf(quote_id):
    if not _can_download_pdf():
        abort(403)
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    return _quote_pdf_response(quote, as_attachment=True)


@bp.route("/<int:quote_id>/imprimir")
@tenant_required
@login_required
def quote_print(quote_id):
    _require_quote_permission("quotes_print")
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    return _quote_pdf_response(quote, as_attachment=False)


@bp.route("/publico/<token>/pdf")
def quote_public_pdf(token):
    from app import Quote, QuoteItem

    quote_id = _quote_id_from_public_token(token)
    if not quote_id:
        abort(404)

    quote = (
        Quote.query.options(
            selectinload(Quote.client),
            selectinload(Quote.seller),
            selectinload(Quote.items).selectinload(QuoteItem.product),
            selectinload(Quote.converted_sale),
        )
        .filter(Quote.id == quote_id)
        .first()
    )
    if quote is None:
        abort(404)
    return _quote_pdf_response(quote, as_attachment=False)


@bp.route("/publico/<token>/aceptar", methods=["GET", "POST"])
def quote_public_accept(token):
    """Accept a quote from its signed public customer link.

    GET is intentionally side-effect free so link scanners, previews and
    crawlers cannot approve a quote just by fetching the URL. The existing
    GET URL remains valid and redirects to the public quote page, where the
    customer can explicitly submit the acceptance form with CSRF protection.
    """
    from app import Quote, db, record_audit

    quote_id = _quote_id_from_public_token(token)
    if not quote_id:
        abort(404)
    quote = Quote.query.filter(Quote.id == quote_id).first()
    if quote is None:
        abort(404)

    # Backward compatibility: old shared acceptance URLs still resolve, but
    # merely viewing/fetching them can no longer change business state.
    if request.method == "GET":
        return redirect(_build_public_quote_url(quote.id))

    status = (quote.status or "BORRADOR").upper()
    now = utcnow()
    if quote.expires_at is not None and quote.expires_at < now and status not in {"APROBADO", "CONVERTIDO", "RECHAZADO", "ANULADO", "VENCIDO"}:
        quote.status = "VENCIDO"
        db.session.commit()
        return redirect(_build_public_quote_url(quote.id))
    if status in {"VENCIDO", "RECHAZADO", "ANULADO", "CONVERTIDO"}:
        return redirect(_build_public_quote_url(quote.id))
    if status != "APROBADO":
        quote.status = "APROBADO"
        record_audit(
            action="quote_public_accept",
            entity="quote",
            entity_id=quote.id,
            detail=f"Presupuesto aceptado por cliente {quote.number or quote.id}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    return redirect(_build_public_quote_url(quote.id))


@bp.route("/publico/<token>")
def quote_public_view(token):
    from app import Company, Quote, QuoteItem

    quote_id = _quote_id_from_public_token(token)
    if not quote_id:
        abort(404)

    quote = (
        Quote.query.options(
            selectinload(Quote.client),
            selectinload(Quote.seller),
            selectinload(Quote.items).selectinload(QuoteItem.product),
            selectinload(Quote.converted_sale),
        )
        .filter(Quote.id == quote_id)
        .first()
    )
    if quote is None:
        abort(404)
    company = Company.query.filter_by(id=quote.company_id).first()
    return render_template(
        "presupuestos/public_view.html",
        quote=quote,
        display_observations=_quote_observations_for_display(quote, company=company),
        rows=_quote_rows(quote),
        charge_rows=_quote_charge_display_rows(quote),
        pdf_url=_build_public_quote_pdf_url(quote.id),
        accept_url=_build_public_quote_accept_url(quote.id),
        whatsapp_number=_company_whatsapp_digits(company),
    )


@bp.route("/<int:quote_id>/whatsapp")
@tenant_required
@login_required
def share_whatsapp(quote_id):
    from app import Company
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    _require_quote_permission("quotes_share_whatsapp")
    phone = _quote_client_whatsapp_phone(quote)
    company = Company.query.filter_by(id=quote.company_id).first()
    message = _build_quote_whatsapp_message(quote, company)
    public_url = _build_public_quote_url(quote.id)
    return render_template("presupuestos/whatsapp_dialog.html", quote=quote, entered_phone=phone, message=message, pdf_url=public_url)


@bp.route("/<int:quote_id>/whatsapp", methods=["POST"])
@tenant_required
@login_required
def share_whatsapp_post(quote_id):
    from app import Company, record_audit
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    _require_quote_permission("quotes_share_whatsapp")
    phone = _quote_client_whatsapp_phone(quote)
    if not phone:
        flash(_quote_missing_whatsapp_phone_message(quote), "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    company = Company.query.filter_by(id=quote.company_id).first()
    message = _build_quote_whatsapp_message(quote, company)
    public_url = _build_public_quote_url(quote.id)
    record_audit(action="quote_share_whatsapp", entity="quote", entity_id=quote.id, detail=f"Compartido por WhatsApp {quote.number or quote.id}", ip_address=request.remote_addr)
    return redirect(build_whatsapp_share_url(phone=phone, message=message, document_url=public_url, document_label="Presupuesto"))


@bp.route("/<int:quote_id>/convertir", methods=["POST"])
@tenant_required
@login_required
def convert_to_sale(quote_id):
    from app import Product, Quote, db, record_audit, scope_query_to_company

    _require_quote_permission("quotes_convert")
    quote_query = scope_query_to_company(db.session.query(Quote).options(selectinload(Quote.items)), Quote)
    from stockarmobile.branch_context import get_active_branch_id
    active_branch_id = get_active_branch_id()
    if active_branch_id is not None:
        quote_query = quote_query.filter(Quote.branch_id == active_branch_id)
    quote = quote_query.filter(Quote.id == quote_id).first_or_404()
    _require_owned_or_authorized(quote)
    status = (quote.status or "BORRADOR").strip().upper()
    if status == "CONVERTIDO" and quote.converted_sale_id:
        return redirect(url_for("sales.view_sale", sale_id=quote.converted_sale_id))
    if status != "APROBADO":
        flash("Solo se puede convertir un presupuesto aprobado.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    if quote.expires_at is not None and quote.expires_at < utcnow():
        quote.status = "VENCIDO"
        db.session.commit()
        flash("El presupuesto está vencido. Revisá el presupuesto antes de convertirlo.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    payload_items = []
    product_ids = []
    line_discounts = {}
    quote_items_by_id = {}
    for item in quote.items:
        product_id = int(item.product_id or 0)
        if product_id <= 0:
            raise ValueError("Solo se pueden convertir presupuestos con productos asociados.")
        product_ids.append(product_id)
        quote_items_by_id[int(item.id)] = item
        payload_items.append(
            {
                "quoteItemId": int(item.id),
                "productId": product_id,
                "name": item.description,
                "price": float(item.unit_price or 0),
                "quantity": float(item.quantity or 0),
            }
        )
        quantity = float(item.quantity or 0)
        line_discounts[str(product_id)] = float(item.discount or 0) / quantity if quantity > 0 else 0.0

    if not payload_items:
        flash("El presupuesto no tiene productos para convertir.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    products = {
        product.id: product
        for product in scope_query_to_company(db.session.query(Product), Product)
        .filter(Product.id.in_(sorted(set(product_ids))))
        .all()
    }
    cart_items = []
    stock_shortages = []
    skipped_lines = 0
    for row in payload_items:
        product = products.get(int(row["productId"]))
        if product is None:
            skipped_lines += 1
            continue
        from stockarmobile.branch_context import get_active_branch_id
        from stockarmobile.branch_inventory import available_stock
        active_branch_id = get_active_branch_id()
        target_branch_id = quote.branch_id or active_branch_id
        if active_branch_id is not None and quote.branch_id is not None and int(quote.branch_id) != int(active_branch_id):
            flash("El presupuesto pertenece a otra sucursal. Cambiá la sucursal activa para convertirlo.", "warning")
            return redirect(url_for("quotes.view_quote", quote_id=quote.id))
        max_stock = max(available_stock(product, target_branch_id) if target_branch_id is not None else float(product.stock or 0), 0.0)
        requested_qty = max(float(row["quantity"] or 0), 0.0)
        if requested_qty > max_stock:
            stock_shortages.append(
                f"{product.name}: solicitado {requested_qty:g}, disponible {max_stock:g}"
            )
            continue
        if requested_qty <= 0:
            skipped_lines += 1
            continue
        quote_item = quote_items_by_id.get(int(row.get("quoteItemId") or 0))
        cart_item = _quote_cart_prefill_item(quote_item, product, quantity=requested_qty)
        cart_items.append(cart_item)

    if stock_shortages:
        preview = "; ".join(stock_shortages[:5])
        extra = f" Otros faltantes: {len(stock_shortages) - 5}." if len(stock_shortages) > 5 else ""
        flash(
            "No se puede convertir porque el stock actual no alcanza lo cotizado: "
            + preview + extra + " Modificá el presupuesto y volvé a intentar.",
            "warning",
        )
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    if not cart_items:
        flash("No se pudo cargar el presupuesto al carrito porque no hay stock disponible.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    import sales as sales_blueprint

    sales_blueprint._set_quote_cart_prefill(
        {
            "source": "quote",
            "quote_id": quote.id,
            "quote_number": quote.number or f"P-{quote.id:06d}",
            "checkout_token": f"quote-cart-{quote.id}",
            "client_id": quote.client_id or "",
            "note": (quote.observations or "")[:255],
            "document_type": "venta",
            "general_discount": float(max((quote.discount or 0) - sum((item.discount or 0) for item in quote.items), 0)),
            "surcharge": float(quote.surcharge or 0),
            "discount_applied_amount": float(max((quote.discount or 0) - sum((item.discount or 0) for item in quote.items), 0)),
            "surcharge_applied_amount": float(quote.surcharge or 0),
            "discount_type": quote.discount_type,
            "discount_value": float(quote.discount_value) if quote.discount_value is not None else None,
            "discount_reason": quote.discount_reason,
            "surcharge_type": quote.surcharge_type,
            "surcharge_value": float(quote.surcharge_value) if quote.surcharge_value is not None else None,
            "surcharge_reason": quote.surcharge_reason,
            "tax_amount": float(quote.tax or 0),
            "quote_total": float(quote.total_amount or 0),
            "quote_subtotal": float(quote.subtotal or 0),
            "quote_discount": float(quote.discount or 0),
            "quote_surcharge": float(quote.surcharge or 0),
            "quote_charges": _quote_charge_snapshot(quote),
            "line_discounts": line_discounts,
            "auto_open_cart": True,
            "items": cart_items,
        }
    )

    record_audit(
        action="quote_convert_prepare",
        entity="quote",
        entity_id=quote.id,
        detail=f"Presupuesto preparado para carrito POS ({len(cart_items)} líneas)",
        ip_address=request.remote_addr,
    )
    if skipped_lines:
        flash(
            f"Presupuesto cargado al carrito. {skipped_lines} línea(s) no se agregaron por falta de stock/producto.",
            "warning",
        )
    else:
        flash("Presupuesto cargado al carrito. Ahora puedes revisar y procesar la venta.", "success")
    return redirect(url_for("sales.index"))


@bp.route("/<int:quote_id>/email", methods=["POST"])
@tenant_required
@login_required
def email_quote(quote_id):
    quote = _quote_lookup(quote_id)
    _require_owned_or_authorized(quote)
    _require_quote_permission("quotes_email")
    if not quote.client or not quote.client.email:
        flash("El cliente no tiene email registrado.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))
    from app import record_audit

    smtp_host = (current_app.config.get("SMTP_HOST") or "").strip()
    smtp_user = (current_app.config.get("SMTP_USER") or "").strip()
    smtp_password = current_app.config.get("SMTP_PASSWORD") or ""
    smtp_port = int(current_app.config.get("SMTP_PORT") or 587)
    smtp_use_tls = bool(current_app.config.get("SMTP_USE_TLS", True))
    smtp_from = (current_app.config.get("SMTP_FROM_EMAIL") or smtp_user or "no-reply@stockarmobile.com").strip()

    if not smtp_host:
        flash("El envío de presupuestos por email no está configurado. Configurá SMTP antes de usar esta acción.", "warning")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    try:
        pdf_response = _quote_pdf_response(quote, as_attachment=False)
        pdf_bytes = pdf_response.get_data()
        message = EmailMessage()
        message["Subject"] = f"Presupuesto {quote.number or f'P-{quote.id:06d}'} - {getattr(quote.company, 'name', 'StockArmobile')}"
        message["From"] = smtp_from
        message["To"] = quote.client.email
        message.set_content(
            f"Hola {getattr(quote.client, 'name', '')},\n\n"
            f"Adjuntamos el presupuesto {quote.number or f'P-{quote.id:06d}'}. "
            "También podés consultarlo desde el enlace incluido en el PDF.\n\n"
            "Saludos."
        )
        message.add_attachment(
            pdf_bytes,
            maintype="application",
            subtype="pdf",
            filename=f"presupuesto_{quote.id}.pdf",
        )
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
            smtp.ehlo()
            if smtp_use_tls:
                smtp.starttls()
                smtp.ehlo()
            if smtp_user:
                smtp.login(smtp_user, smtp_password)
            smtp.send_message(message)
    except Exception:
        current_app.logger.exception("No se pudo enviar presupuesto por email: quote_id=%s", quote.id)
        flash("No se pudo enviar el presupuesto por email. Revisá la configuración SMTP.", "danger")
        return redirect(url_for("quotes.view_quote", quote_id=quote.id))

    record_audit(
        action="quote_email_sent",
        entity="quote",
        entity_id=quote.id,
        detail=f"Presupuesto enviado por email a {quote.client.email}",
        ip_address=request.remote_addr,
    )
    flash(f"Presupuesto enviado a {quote.client.email}.", "success")
    return redirect(url_for("quotes.view_quote", quote_id=quote.id))
