"""Build legally explicit WSFEv1 requests from immutable POS sale snapshots."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .certificates import normalize_cuit
from .exceptions import FiscalAuthorizationError, FiscalConfigurationError, FiscalCredentialError


CENT = Decimal("0.01")
VAT_RATES = {
    3: Decimal("0.00"),
    4: Decimal("10.50"),
    5: Decimal("21.00"),
    6: Decimal("27.00"),
    8: Decimal("5.00"),
    9: Decimal("2.50"),
}
DOCUMENT_TYPES = {
    "factura_a": (1, "A"),
    "factura_b": (6, "B"),
    "factura_c": (11, "C"),
}
ISSUER_C_CONDITIONS = {4, 6, 13, 16}


def _money(value, label: str) -> Decimal:
    try:
        amount = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FiscalAuthorizationError(f"El importe {label} no es válido.") from exc
    if not amount.is_finite():
        raise FiscalAuthorizationError(f"El importe {label} debe ser finito.")
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def _snapshot(sale) -> dict:
    raw = getattr(sale, "fiscal_receiver_snapshot_json", None)
    if not raw:
        raise FiscalAuthorizationError(
            "Esta venta no tiene una fotografía fiscal del cliente. Las ventas anteriores a la configuración fiscal deben revisarse y no pueden facturarse automáticamente."
        )
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise FiscalAuthorizationError("La fotografía fiscal del receptor de la venta está dañada.") from exc
    if not isinstance(payload, dict):
        raise FiscalAuthorizationError("La fotografía fiscal del receptor no tiene un formato válido.")
    return payload


def _sale_items(sale):
    items = list(getattr(sale, "items", None) or [])
    if not items:
        raise FiscalAuthorizationError("La venta no tiene renglones de productos para respaldar la factura fiscal.")
    return items


class FiscalInvoiceBuilder:
    @staticmethod
    def build(*, company, sale, config: dict, pos_number: int) -> dict:
        """Build A/B/C global totals from immutable product and receiver snapshots.

        No tax treatment is inferred from Product.tax or from the sale total.
        Unsupported/missing tax data fail closed.
        """
        if getattr(sale, "company_id", None) != getattr(company, "id", None):
            raise FiscalAuthorizationError("La venta no pertenece a la empresa emisora.")
        if not bool(getattr(sale, "requiere_comprobante", False)):
            raise FiscalAuthorizationError("La venta no fue marcada para emitir comprobante fiscal.")
        status = str(getattr(sale, "status", "") or "").strip().lower()
        if status not in {"confirmada", "confirmed", "aprobada", "approved", "completada", "complete"}:
            raise FiscalAuthorizationError("Solo se puede facturar una venta confirmada.")
        if not getattr(sale, "fiscal_snapshot_captured_at", None):
            raise FiscalAuthorizationError("La venta no tiene una fotografía fiscal inmutable. No se autoriza completar sus datos retroactivamente.")

        fiscal = (config or {}).get("fiscal") or {}
        issuer_cuit = normalize_cuit(getattr(company, "tax_id", None))
        issuer_condition_raw = fiscal.get("iva_condition_id")
        try:
            issuer_condition = int(issuer_condition_raw)
        except (TypeError, ValueError) as exc:
            raise FiscalConfigurationError("Configurá la condición frente al IVA del emisor en Datos fiscales antes de emitir.") from exc

        selected_type = str(getattr(sale, "tipo_comprobante", None) or "").strip().lower()
        if selected_type not in DOCUMENT_TYPES:
            raise FiscalAuthorizationError("El comprobante seleccionado no es una Factura A, B o C compatible con WSFEv1.")
        cbte_tipo, document_class = DOCUMENT_TYPES[selected_type]
        if issuer_condition == 1 and document_class not in {"A", "B"}:
            raise FiscalAuthorizationError("Un emisor Responsable Inscripto debe seleccionar Factura A o B.")
        if issuer_condition in ISSUER_C_CONDITIONS and document_class != "C":
            raise FiscalAuthorizationError("La condición fiscal del emisor requiere Factura C.")
        if issuer_condition not in {1, 4, 6, 13, 16}:
            raise FiscalAuthorizationError("La condición fiscal del emisor todavía no está habilitada para este flujo fiscal.")

        receiver = _snapshot(sale)
        try:
            receiver_doc_type = int(receiver["doc_type"])
            receiver_doc_number = str(receiver["doc_number"] or "").strip()
            receiver_condition = int(receiver["iva_condition_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("Completá tipo/número de documento y condición IVA del receptor en la ficha del cliente.") from exc
        if not receiver.get("legal_name"):
            raise FiscalAuthorizationError("El receptor no tiene razón social o nombre fiscal.")
        if receiver_doc_type == 80:
            try:
                receiver_doc_number = normalize_cuit(receiver_doc_number)
            except FiscalCredentialError as exc:
                raise FiscalAuthorizationError("La CUIT del receptor no es válida.") from exc
        elif not all(character.isascii() and (character.isdigit() or character in " -") for character in receiver_doc_number):
            raise FiscalAuthorizationError("El documento del receptor contiene caracteres no válidos.")
        else:
            receiver_doc_number = "".join(character for character in receiver_doc_number if character.isdigit())
        if receiver_doc_type == 99:
            if receiver_doc_number not in {"", "0"} or receiver_condition != 5:
                raise FiscalAuthorizationError("Consumidor final debe usar documento 0 y condición IVA Consumidor Final.")
            receiver_doc_number = "0"
        elif receiver_doc_type in {80, 86, 87}:
            if len(receiver_doc_number) != 11:
                raise FiscalAuthorizationError("CUIT, CUIL y CDI del receptor deben tener 11 dígitos.")
        elif receiver_doc_type == 96:
            if not 7 <= len(receiver_doc_number) <= 8:
                raise FiscalAuthorizationError("El DNI del receptor debe tener 7 u 8 dígitos.")
        else:
            raise FiscalAuthorizationError("El tipo de documento del receptor no está habilitado para este flujo.")

        if receiver_doc_type == 80 and receiver_doc_number == issuer_cuit:
            raise FiscalAuthorizationError("El CUIT receptor no puede coincidir con el CUIT emisor.")
        if document_class == "A" and (receiver_doc_type != 80 or len(receiver_doc_number) != 11):
            raise FiscalAuthorizationError("Factura A requiere identificar al receptor con CUIT de 11 dígitos.")

        items = _sale_items(sale)
        net_taxable = Decimal("0.00")
        exempt = Decimal("0.00")
        non_taxed = Decimal("0.00")
        iva_by_rate: dict[int, list[Decimal]] = {}
        expected_sale_tax = Decimal("0.00")
        line_total_sum = Decimal("0.00")

        for index, item in enumerate(items, start=1):
            treatment = getattr(item, "fiscal_iva_treatment_snapshot", None)
            rate_id_raw = getattr(item, "fiscal_iva_rate_id_snapshot", None)
            includes_iva = getattr(item, "fiscal_price_includes_iva_snapshot", None)
            if document_class != "C" and treatment not in {"gravado", "exento", "no_gravado"}:
                raise FiscalAuthorizationError(
                    f"El producto del renglón {index} no tenía tratamiento fiscal IVA configurado al confirmar la venta."
                )
            amount = _money(getattr(item, "total_amount", None), f"del renglón {index}")
            if amount < 0:
                raise FiscalAuthorizationError(f"El importe del renglón {index} no puede ser negativo.")
            line_total_sum += amount

            if document_class == "C":
                # For type C ARCA requires the full subtotal in ImpNeto and
                # zero ImpTotConc/ImpOpEx/ImpIVA; no IVA is discriminated.
                continue

            if treatment == "gravado":
                try:
                    rate_id = int(rate_id_raw)
                    rate = VAT_RATES[rate_id]
                except (TypeError, ValueError, KeyError) as exc:
                    raise FiscalAuthorizationError(f"El producto del renglón {index} tiene una alícuota ARCA inválida o sin configurar.") from exc
                if includes_iva not in (True, False):
                    raise FiscalAuthorizationError(f"Indicá si el precio del producto del renglón {index} incluye IVA.")
                if includes_iva:
                    denominator = Decimal("1.00") + rate / Decimal("100.00")
                    base = (amount / denominator).quantize(CENT, rounding=ROUND_HALF_UP)
                    vat = amount - base
                else:
                    base = amount
                    vat = (base * rate / Decimal("100.00")).quantize(CENT, rounding=ROUND_HALF_UP)
                    expected_sale_tax += vat
                net_taxable += base
                bucket = iva_by_rate.setdefault(rate_id, [Decimal("0.00"), Decimal("0.00")])
                bucket[0] += base
                bucket[1] += vat
            elif treatment == "exento":
                if rate_id_raw not in (None, "") or includes_iva is not None:
                    raise FiscalAuthorizationError(f"El producto exento del renglón {index} no debe tener alícuota IVA ni marca de precio con IVA.")
                exempt += amount
            else:
                if rate_id_raw not in (None, "") or includes_iva is not None:
                    raise FiscalAuthorizationError(f"El producto no gravado del renglón {index} no debe tener alícuota IVA ni marca de precio con IVA.")
                non_taxed += amount

        sale_tax = _money(getattr(sale, "tax", 0), "IVA total de la venta")
        if abs(sale_tax - expected_sale_tax) > CENT:
            raise FiscalAuthorizationError(
                "El IVA registrado en la venta no coincide con el IVA calculado a partir de las alícuotas fiscales y los precios netos. Revisá los precios y la configuración fiscal; no se corregirá el total automáticamente."
            )

        if document_class == "C":
            if sale_tax != Decimal("0.00"):
                raise FiscalAuthorizationError("Factura C no discrimina IVA; la venta debe tener IVA discriminado igual a cero.")
            # ARCA requires ImpTotConc=0, ImpOpEx=0, ImpIVA=0 and ImpNeto
            # equal to the subtotal for a type C document.
            net_taxable = line_total_sum
            exempt = Decimal("0.00")
            non_taxed = Decimal("0.00")
            iva_by_rate = {}
            vat_total = Decimal("0.00")
        else:
            vat_total = sum((bucket[1] for bucket in iva_by_rate.values()), Decimal("0.00"))

        total = _money(non_taxed + net_taxable + exempt + vat_total, "total fiscal calculado")
        sale_total = _money(getattr(sale, "total_amount", 0), "total de venta")
        if abs(total - sale_total) > CENT:
            raise FiscalAuthorizationError(
                f"El total fiscal calculado ($ {total}) no coincide con el total confirmado de la venta ($ {sale_total}). No se emitió el comprobante."
            )

        sale_date = getattr(sale, "date", None)
        if not isinstance(sale_date, datetime):
            raise FiscalAuthorizationError("La venta no tiene fecha válida para emitir el comprobante.")
        timezone_name = str(getattr(company, "timezone", None) or "America/Argentina/Buenos_Aires")
        try:
            local_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise FiscalConfigurationError("La zona horaria de la empresa no es válida para emitir comprobantes.") from exc
        if sale_date.tzinfo is None:
            sale_date = sale_date.replace(tzinfo=timezone.utc)
        local_sale_date = sale_date.astimezone(local_timezone).date()
        today_local = datetime.now(local_timezone).date()
        if local_sale_date < today_local - timedelta(days=5) or local_sale_date > today_local + timedelta(days=1):
            raise FiscalAuthorizationError(
                "La fecha de la venta está fuera del rango permitido para solicitar CAE. ARCA admite facturas con fecha desde 5 días anteriores hasta 1 día posterior a la fecha de generación."
            )
        if receiver_doc_type == 99 and receiver_doc_number == "0" and total >= Decimal("10000000.00"):
            raise FiscalAuthorizationError(
                "Para operaciones de consumidor final desde $10.000.000, ARCA exige identificar al comprador con CUIT, CUIL, CDI o DNI."
            )
        cbte_date = local_sale_date.strftime("%Y%m%d")

        detail = {
            "Concepto": 1,
            "DocTipo": receiver_doc_type,
            "DocNro": int(receiver_doc_number),
            "CbteDesde": 1,
            "CbteHasta": 1,
            "CbteFch": cbte_date,
            "ImpTotal": total,
            "ImpTotConc": non_taxed,
            "ImpNeto": net_taxable,
            "ImpOpEx": exempt,
            "ImpIVA": vat_total,
            "ImpTrib": Decimal("0.00"),
            "MonId": "PES",
            "MonCotiz": Decimal("1.000000"),
            "CondicionIVAReceptorId": receiver_condition,
        }
        if document_class != "C" and iva_by_rate:
            detail["Iva"] = {
                "AlicIva": [
                    {
                        "Id": rate_id,
                        "BaseImp": values[0].quantize(CENT, rounding=ROUND_HALF_UP),
                        "Importe": values[1].quantize(CENT, rounding=ROUND_HALF_UP),
                    }
                    for rate_id, values in sorted(iva_by_rate.items())
                ]
            }

        presentation_lines = []
        for item in items:
            product = getattr(item, "product", None)
            presentation_lines.append({
                "description": (getattr(product, "name", None) or "Producto")[:200],
                "quantity": Decimal(str(getattr(item, "quantity", 0) or 0)),
                "unit_price": _money(getattr(item, "price", 0), "precio unitario"),
                "discount": _money(getattr(item, "discount", 0), "descuento del renglón"),
                "line_total": _money(getattr(item, "total_amount", 0), "total del renglón"),
                "iva_treatment": getattr(item, "fiscal_iva_treatment_snapshot", None),
                "iva_rate_id": getattr(item, "fiscal_iva_rate_id_snapshot", None),
                "price_includes_iva": getattr(item, "fiscal_price_includes_iva_snapshot", None),
            })

        return {
            "FeCabReq": {"CantReg": 1, "PtoVta": int(pos_number), "CbteTipo": cbte_tipo},
            "FeDetReq": {"FECAEDetRequest": [detail]},
            "receiver": receiver,
            "issuer": {
                "cuit": issuer_cuit,
                "iva_condition_id": issuer_condition,
                "document_class": document_class,
                "legal_name": (fiscal.get("legal_name") or getattr(company, "legal_name", None) or getattr(company, "name", None) or "").strip(),
                "address": (fiscal.get("fiscal_address") or getattr(company, "address", None) or "").strip(),
                "city": getattr(company, "city", None),
                "province": getattr(company, "province", None),
                "postal_code": getattr(company, "postal_code", None),
            },
            "presentation": {"lines": presentation_lines},
            "totals": {
                "ImpTotal": total,
                "ImpTotConc": non_taxed,
                "ImpNeto": net_taxable,
                "ImpOpEx": exempt,
                "ImpIVA": vat_total,
            },
        }
