"""Isolated fiscal DEMO mode; never calls ARCA or the production fiscal gateway."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re


CENT = Decimal("0.01")
THREE_DECIMALS = Decimal("0.001")
MAX_UNIT_PRICE = Decimal("999999999999.99")
MAX_QUANTITY = Decimal("999999.999")
MAX_TOTAL = Decimal("9999999999999999.99")

DEMO_DOCUMENT_TYPES = {
    "factura_a": "Simulación de Factura A",
    "factura_b": "Simulación de Factura B",
    "factura_c": "Simulación de Factura C",
    "presupuesto": "Presupuesto de demostración",
}
ALLOWED_VAT_RATES = {
    Decimal("0"),
    Decimal("10.5"),
    Decimal("21"),
    Decimal("27"),
}


def is_demo_company(company) -> bool:
    """Allow the simulator only for explicitly marked companies with no tax identity/profile."""
    if company is None:
        return False

    trade_name = (getattr(company, "name", None) or "").strip().upper()
    legal_name = (getattr(company, "legal_name", None) or "").strip().upper()
    if not trade_name.endswith(" - DEMO") or not legal_name.endswith(" - DEMO"):
        return False
    if (getattr(company, "tax_id", None) or "").strip():
        return False

    try:
        from app import FiscalConnection
        from services.business_billing_service import BusinessBillingService

        if FiscalConnection.query.filter_by(company_id=company.id).count():
            return False
        config = BusinessBillingService.load_config(company)
        fiscal = config.get("fiscal") or {}
        if (fiscal.get("tax_id") or "").strip():
            return False
    except Exception:
        # Fail closed if eligibility cannot be established.
        return False

    return True


def _decimal(raw_value, field_name: str) -> Decimal:
    text = str(raw_value or "").strip().replace(",", ".")
    if not text:
        raise ValueError(f"Completá {field_name}.")
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field_name.capitalize()} no es un número válido.") from None
    if not value.is_finite():
        raise ValueError(f"{field_name.capitalize()} debe ser un número finito.")
    return value


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_demo_document(document_type: str, raw_items: list[dict]) -> dict:
    """Calculate illustrative amounts using synthetic inputs; no real sale/stock/ARCA operation."""
    document_type = (document_type or "").strip().lower()
    if document_type not in DEMO_DOCUMENT_TYPES:
        raise ValueError("El tipo de documento DEMO no es válido.")
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 15:
        raise ValueError("Ingresá entre 1 y 15 renglones para la simulación.")

    calculated_items = []
    net_total = Decimal("0.00")
    vat_total = Decimal("0.00")
    grand_total = Decimal("0.00")

    for index, raw in enumerate(raw_items, start=1):
        description = str(raw.get("description") or "").strip()[:120]
        if not description:
            raise ValueError(f"Completá la descripción del renglón {index}.")

        quantity = _decimal(raw.get("quantity"), f"cantidad del renglón {index}")
        if quantity <= 0 or quantity > MAX_QUANTITY:
            raise ValueError(f"La cantidad del renglón {index} debe ser mayor a cero y estar dentro del límite.")
        quantity = quantity.quantize(THREE_DECIMALS, rounding=ROUND_HALF_UP)

        unit_price = _decimal(raw.get("unit_price"), f"precio del renglón {index}")
        if unit_price < 0 or unit_price > MAX_UNIT_PRICE:
            raise ValueError(f"El precio del renglón {index} está fuera del rango permitido.")
        unit_price = _money(unit_price)

        vat_rate = _decimal(raw.get("vat_rate", "0"), f"alícuota del renglón {index}")
        if vat_rate not in ALLOWED_VAT_RATES:
            raise ValueError(f"La alícuota del renglón {index} no está habilitada para la simulación.")

        # Factura C is deliberately modeled as a simplified illustrative case
        # with no discriminated VAT. This is not a determination of a tax regime.
        if document_type == "factura_c":
            vat_rate = Decimal("0.00")

        line_net = _money(quantity * unit_price)
        line_vat = _money(line_net * vat_rate / Decimal("100"))
        line_total = _money(line_net + line_vat)

        net_total = _money(net_total + line_net)
        vat_total = _money(vat_total + line_vat)
        grand_total = _money(grand_total + line_total)

        calculated_items.append({
            "description": description,
            "quantity": format(quantity, "f").rstrip("0").rstrip(".") or "0",
            "unit_price": f"{unit_price:.2f}",
            "vat_rate": f"{vat_rate.normalize():f}",
            "net_amount": f"{line_net:.2f}",
            "vat_amount": f"{line_vat:.2f}",
            "total_amount": f"{line_total:.2f}",
        })

    if grand_total > MAX_TOTAL:
        raise ValueError("El total supera el máximo admitido para una simulación.")

    return {
        "document_type": document_type,
        "document_label": DEMO_DOCUMENT_TYPES[document_type],
        "items": calculated_items,
        "net_amount": net_total,
        "vat_amount": vat_total,
        "total_amount": grand_total,
        "currency_code": "ARS",
        "vat_note": (
            "IVA no discriminado en este ejemplo simplificado de Factura C."
            if document_type == "factura_c"
            else "El IVA y sus alícuotas son ilustrativos y no constituyen una liquidación fiscal."
        ),
    }


def normalize_request_key(value: str) -> str:
    """Validate the browser-generated idempotency token used to avoid double submissions."""
    import uuid

    try:
        return str(uuid.UUID(str(value or "").strip()))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("La clave de la simulación venció. Actualizá la página e intentá nuevamente.") from None
