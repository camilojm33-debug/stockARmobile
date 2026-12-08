"""Build immutable WSFEXv1 Factura E payloads from confirmed sales.

The initial runtime scope is export of services (Tipo_expo=2). Export goods,
customs permits, export notes and simplified-export optional fields are not
silently inferred; they require their own validated workflows.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .certificates import normalize_cuit
from .exceptions import FiscalAuthorizationError, FiscalConfigurationError
from .wsfexv1_client import validate_export_invoice_request


CENT = Decimal("0.01")
SIX = Decimal("0.000001")


def _decimal(value, label: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FiscalAuthorizationError(f"El {label} de la exportación no es válido.") from exc
    if not number.is_finite():
        raise FiscalAuthorizationError(f"El {label} de la exportación debe ser finito.")
    return number


def _money(value, label: str) -> Decimal:
    number = _decimal(value, label)
    return number.quantize(CENT, rounding=ROUND_HALF_UP)


def _date_yyyymmdd(value, label: str) -> str:
    raw = str(value or "").strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        raw = raw.replace("-", "")
    if len(raw) != 8 or not raw.isdigit():
        raise FiscalAuthorizationError(f"Informá {label} con formato AAAAMMDD.")
    try:
        datetime.strptime(raw, "%Y%m%d")
    except ValueError as exc:
        raise FiscalAuthorizationError(f"La fecha {label} no existe en el calendario.") from exc
    return raw


def _local_sale_date(company, sale) -> str:
    sale_date = getattr(sale, "date", None)
    if not isinstance(sale_date, datetime):
        raise FiscalAuthorizationError("La venta no tiene una fecha válida para Factura E.")
    timezone_name = str(getattr(company, "timezone", None) or "America/Argentina/Buenos_Aires")
    try:
        local_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise FiscalConfigurationError("La zona horaria de la empresa no es válida.") from exc
    if sale_date.tzinfo is None:
        sale_date = sale_date.replace(tzinfo=timezone.utc)
    return sale_date.astimezone(local_timezone).strftime("%Y%m%d")


def _unit_code(export_data, item, index, total_items) -> int:
    raw_codes = export_data.get("unit_codes")
    product = getattr(item, "product", None)
    product_id = getattr(product, "id", None)
    raw = None
    if isinstance(raw_codes, list):
        if len(raw_codes) != total_items:
            raise FiscalAuthorizationError("unit_codes debe contener un código de unidad por cada renglón de la venta.")
        raw = raw_codes[index]
    elif isinstance(raw_codes, dict):
        for key in (str(product_id), str(index + 1), str(index), "default"):
            if key in raw_codes:
                raw = raw_codes[key]
                break
    if raw in (None, ""):
        raw = export_data.get("unit_code")
    try:
        unit = int(raw)
    except (TypeError, ValueError) as exc:
        raise FiscalAuthorizationError(
            f"Falta la unidad de medida ARCA del producto del renglón {index + 1}. Consultá el catálogo WSFEX antes de emitir."
        ) from exc
    if not 0 <= unit <= 99:
        raise FiscalAuthorizationError(f"La unidad de medida del renglón {index + 1} no es válida.")
    return unit


class FiscalExportInvoiceBuilder:
    """Build a WSFEX Factura E for a completed service-export sale."""

    @staticmethod
    def build_service_invoice(*, company, sale, config: dict, pos_number: int, export_data: dict) -> dict:
        if not isinstance(export_data, dict):
            raise FiscalAuthorizationError("Faltan los datos comerciales del comprador del exterior.")
        if export_data.get("confirm_service_export") is not True:
            raise FiscalAuthorizationError("Confirmá que esta operación corresponde a una exportación de servicios (no de bienes) antes de emitir Factura E.")
        if not bool(getattr(sale, "requiere_comprobante", False)):
            raise FiscalAuthorizationError("La venta no fue marcada para emitir un comprobante fiscal.")
        if getattr(sale, "company_id", None) != getattr(company, "id", None):
            raise FiscalAuthorizationError("La venta no pertenece a la empresa emisora.")
        if str(getattr(sale, "tipo_comprobante", "") or "").strip().lower() != "factura_e":
            raise FiscalAuthorizationError("La venta debe estar seleccionada como Factura E antes de emitir.")
        status = str(getattr(sale, "status", "") or "").strip().lower()
        if status not in {"confirmada", "confirmed", "aprobada", "approved", "completada", "complete"}:
            raise FiscalAuthorizationError("Solo se puede emitir Factura E desde una venta confirmada.")

        fiscal = (config or {}).get("fiscal") or {}
        raw_iva_condition = fiscal.get("iva_condition_id")
        try:
            issuer_iva_condition = int(raw_iva_condition) if raw_iva_condition not in (None, "") else None
        except (TypeError, ValueError) as exc:
            raise FiscalConfigurationError("La condición frente al IVA del emisor no es válida.") from exc
        if issuer_iva_condition is None:
            raise FiscalConfigurationError("Completá la condición frente al IVA del emisor antes de utilizar WSFEXv1.")
        if issuer_iva_condition == 6:
            raise FiscalAuthorizationError(
                "ARCA indica que los monotributistas emitan Factura E mediante Comprobantes en línea "
                "con un punto de venta específico para esa modalidad. Este módulo utiliza WSFEXv1/FEEWS; "
                "no lo uses para esta CUIT monotributista."
            )
        try:
            issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
        except Exception as exc:
            raise FiscalConfigurationError("La empresa no tiene una CUIT emisora válida para WSFEXv1.") from exc
        issuer_name = str(
            fiscal.get("legal_name") or getattr(company, "legal_name", None)
            or getattr(company, "name", None) or ""
        ).strip()
        issuer_address = str(
            fiscal.get("fiscal_address") or getattr(company, "address", None) or ""
        ).strip()
        if not issuer_name or not issuer_address:
            raise FiscalConfigurationError("Completá razón social y domicilio fiscal del emisor antes de emitir Factura E.")

        buyer_name = str(export_data.get("buyer_name") or "").strip()
        buyer_address = str(export_data.get("buyer_address") or "").strip()
        foreign_tax_id = str(export_data.get("foreign_tax_id") or "").strip()
        if not buyer_name or not buyer_address or not foreign_tax_id:
            raise FiscalAuthorizationError("Factura E requiere nombre fiscal, domicilio y número impositivo del comprador del exterior.")
        if len(buyer_name) > 200:
            raise FiscalAuthorizationError("El nombre/razón social del comprador no puede superar 200 caracteres.")
        if len(buyer_address) > 300:
            raise FiscalAuthorizationError("El domicilio del comprador no puede superar 300 caracteres.")
        if len(foreign_tax_id) > 50:
            raise FiscalAuthorizationError("La identificación fiscal extranjera no puede superar los 50 caracteres admitidos por WSFEX.")
        country_code = export_data.get("destination_country_code")
        try:
            country_code = int(country_code)
        except (TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("Seleccioná el código de país de destino devuelto por ARCA.") from exc
        if not 1 <= country_code <= 999:
            raise FiscalAuthorizationError("El código de país de destino no es válido.")

        currency = str(export_data.get("currency_code") or "").strip().upper()
        if len(currency) != 3 or not currency.isalnum():
            raise FiscalAuthorizationError("Seleccioná un código de moneda WSFEX de tres caracteres.")
        if currency == "PES":
            exchange_rate = Decimal("1.000000")
        else:
            exchange_rate = _decimal(export_data.get("exchange_rate"), "tipo de cambio")
            if exchange_rate <= 0:
                raise FiscalAuthorizationError("El tipo de cambio debe ser mayor que cero.")
            exchange_rate = exchange_rate.quantize(SIX, rounding=ROUND_HALF_UP)
        quote_date = None
        invoice_date = _local_sale_date(company, sale)
        timezone_name = str(getattr(company, "timezone", None) or "America/Argentina/Buenos_Aires")
        try:
            local_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise FiscalConfigurationError("La zona horaria de la empresa no es válida.") from exc
        today_local = datetime.now(local_timezone).date()
        invoice_local_date = datetime.strptime(invoice_date, "%Y%m%d").date()
        if (invoice_local_date - today_local).days < -5 or (invoice_local_date - today_local).days > 5:
            raise FiscalAuthorizationError("La fecha de Factura E debe estar dentro del rango de cinco días anteriores o posteriores a la fecha de solicitud, según ARCA.")
        if (invoice_local_date.year, invoice_local_date.month) > (today_local.year, today_local.month):
            raise FiscalAuthorizationError("La fecha de una exportación de servicios no puede quedar en un mes posterior al mes en curso.")
        if currency != "PES":
            quote_date = _date_yyyymmdd(export_data.get("quote_date"), "la fecha de cotización ARCA")
            if quote_date >= invoice_date:
                raise FiscalAuthorizationError("La cotización de referencia debe corresponder a un día anterior a la fecha del comprobante.")

        payment_method = str(export_data.get("payment_method") or "").strip()
        if len(payment_method) > 50:
            raise FiscalAuthorizationError("La forma de pago no puede superar 50 caracteres.")
        payment_date = _date_yyyymmdd(export_data.get("payment_date"), "la fecha de pago")
        try:
            language = int(export_data.get("language_code", 1))
        except (TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("Idioma_cbte debe ser 1 (español), 2 (inglés) o 3 (portugués).") from exc
        if language not in {1, 2, 3}:
            raise FiscalAuthorizationError("Idioma_cbte debe ser 1 (español), 2 (inglés) o 3 (portugués).")

        items = list(getattr(sale, "items", None) or [])
        if not items:
            raise FiscalAuthorizationError("La venta no tiene renglones para construir Factura E.")
        built_items = []
        presentation_lines = []
        total = Decimal("0.00")
        for index, item in enumerate(items):
            product = getattr(item, "product", None)
            description = str(getattr(product, "name", None) or "Servicio").strip()
            if not description or len(description) > 4000:
                raise FiscalAuthorizationError(f"La descripción del servicio del renglón {index + 1} debe tener hasta 4000 caracteres.")
            quantity = _decimal(getattr(item, "quantity", None), f"cantidad del renglón {index + 1}")
            if quantity <= 0:
                raise FiscalAuthorizationError(f"La cantidad del renglón {index + 1} debe ser mayor que cero.")
            local_unit_price = _decimal(getattr(item, "price", None), f"precio del renglón {index + 1}")
            local_line_total = _money(getattr(item, "total_amount", None), f"total del renglón {index + 1}")
            if local_unit_price < 0 or local_line_total < 0:
                raise FiscalAuthorizationError(f"Los importes del renglón {index + 1} no pueden ser negativos.")
            local_gross = quantity * local_unit_price
            local_discount = local_gross - local_line_total
            if local_discount < Decimal("-0.01"):
                raise FiscalAuthorizationError(f"El descuento del renglón {index + 1} no puede ser negativo.")
            local_discount = max(local_discount, Decimal("0"))
            divisor = exchange_rate
            unit_price = (local_unit_price / divisor).quantize(SIX, rounding=ROUND_HALF_UP)
            discount = (local_discount / divisor).quantize(SIX, rounding=ROUND_HALF_UP)
            line_total = (local_line_total / divisor).quantize(CENT, rounding=ROUND_HALF_UP)
            unit_code = _unit_code(export_data, item, index, len(items))
            if unit_code in {0, 97, 99}:
                raise FiscalAuthorizationError(
                    f"La unidad ARCA {unit_code} del renglón {index + 1} requiere reglas de importe especiales; elegí una unidad estándar del catálogo para este flujo de servicios."
                )
            product_code = str(
                getattr(product, "barcode", None) or getattr(product, "sku", None)
                or getattr(product, "id", None) or index + 1
            )[:50]
            built_items.append({
                "Pro_codigo": product_code,
                "Pro_ds": description,
                "Pro_qty": quantity.quantize(SIX, rounding=ROUND_HALF_UP),
                "Pro_umed": unit_code,
                "Pro_precio_uni": unit_price,
                "Pro_bonificacion": discount,
                "Pro_total_item": line_total,
            })
            presentation_lines.append({
                "description": description,
                "quantity": quantity,
                "unit_code": unit_code,
                "unit_price": unit_price,
                "discount": discount,
                "line_total": line_total,
            })
            total += line_total
        total = total.quantize(CENT, rounding=ROUND_HALF_UP)

        cmp = {
            "Fecha_cbte": invoice_date,
            "Cbte_Tipo": 19,
            "Punto_vta": int(pos_number),
            "Tipo_expo": 2,
            "Dst_cmp": country_code,
            "Cliente": buyer_name,
            "Domicilio_cliente": buyer_address,
            "Id_impositivo": foreign_tax_id,
            "Moneda_Id": currency,
            "Moneda_ctz": exchange_rate,
            "Imp_total": total,
            "Forma_pago": payment_method,
            "Idioma_cbte": language,
            "Fecha_pago": payment_date,
            "Items": {"Item": built_items},
        }
        optional_text = {
            "Obs": (export_data.get("observation") or "").strip(),
            "Obs_comerciales": (export_data.get("commercial_observations") or "").strip(),
        }
        if len(optional_text["Obs"]) > 1000 or len(optional_text["Obs_comerciales"]) > 4000:
            raise FiscalAuthorizationError("Las observaciones superan el máximo de caracteres permitido por WSFEX.")
        cmp.update({key: value for key, value in optional_text.items() if value})
        cmp = validate_export_invoice_request(cmp)

        sale_total = _money(getattr(sale, "total_amount", None), "total de la venta")
        expected_local_total = sum(
            (_money(getattr(item, "total_amount", None), "total de renglón") for item in items),
            Decimal("0.00"),
        )
        if abs(expected_local_total - sale_total) > Decimal("0.01"):
            raise FiscalAuthorizationError("El total de la venta no coincide con sus renglones; no se emitió Factura E.")
        expected_export_total = (sale_total / exchange_rate).quantize(CENT, rounding=ROUND_HALF_UP)
        if abs(expected_export_total - total) > max(Decimal("0.01") * len(items), total * Decimal("0.0001")):
            raise FiscalAuthorizationError("La conversión de moneda no coincide con el total fiscal de los renglones.")

        return {
            "Cmp": cmp,
            "issuer": {
                "cuit": issuer_cuit,
                "legal_name": issuer_name,
                "address": issuer_address,
                "city": getattr(company, "city", None),
                "province": getattr(company, "province", None),
                "postal_code": getattr(company, "postal_code", None),
                "iva_condition_id": issuer_iva_condition,
            },
            "receiver": {
                "legal_name": buyer_name,
                "address": buyer_address,
                "country_code": country_code,
                "country_name": str(export_data.get("destination_country_name") or "").strip()[:120],
                "foreign_tax_id": foreign_tax_id,
            },
            "presentation": {"lines": presentation_lines},
            "quote_date": quote_date,
            "totals": {"Imp_total": total, "currency_code": currency, "exchange_rate": exchange_rate},
        }
