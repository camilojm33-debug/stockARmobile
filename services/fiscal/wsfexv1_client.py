"""SOAP 1.1 client and request validation for ARCA WSFEXv1 export invoices.

This module is intentionally separate from WSFEv1: export invoices use a
different SOAP namespace, WSAA service name, request schema and reconciliation
methods. The first supported runtime case is Factura E for export of services
(Cbte_Tipo=19, Tipo_expo=2).
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime
import xml.etree.ElementTree as ET

import requests

from .exceptions import FiscalAuthorizationError, FiscalTransportError
from .wsfev1_client import SOAP_ENV, _append_value, _local_name, _to_value


WSFEX_ENDPOINTS = {
    "homologacion": "https://wswhomo.afip.gov.ar/wsfexv1/service.asmx",
    "produccion": "https://servicios1.afip.gov.ar/wsfexv1/service.asmx",
}
WSFEX_NS = "http://ar.gov.afip.dif.fexv1/"
CENT = Decimal("0.01")
SIX_PLACES = Decimal("0.000001")


def _decimal(value, label: str, *, places=CENT, minimum=None) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FiscalAuthorizationError(f"El campo {label} no contiene un número válido.") from exc
    if not number.is_finite():
        raise FiscalAuthorizationError(f"El campo {label} debe ser un número finito.")
    number = number.quantize(places, rounding=ROUND_HALF_UP)
    if minimum is not None and number < minimum:
        raise FiscalAuthorizationError(f"El campo {label} no puede ser menor que {minimum}.")
    return number


def _int(value, label: str, *, minimum=0, maximum=None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise FiscalAuthorizationError(f"El campo {label} debe ser un número entero.") from exc
    if parsed < minimum or (maximum is not None and parsed > maximum):
        upper = f" y no puede superar {maximum}" if maximum is not None else ""
        raise FiscalAuthorizationError(f"El campo {label} debe ser mayor o igual a {minimum}{upper}.")
    return parsed


def _single_row(value, label: str) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        return value[0]
    raise FiscalAuthorizationError(f"WSFEXv1 no devolvió {label} en un formato válido.")


def extract_fex_block(response, key: str):
    """Find a named WSFEX result/error block despite SOAP wrapper nesting."""
    if isinstance(response, dict):
        if key in response:
            return response[key]
        for value in response.values():
            found = extract_fex_block(value, key)
            if found is not None:
                return found
    elif isinstance(response, list):
        for value in response:
            found = extract_fex_block(value, key)
            if found is not None:
                return found
    return None


def _fex_error_message(response: dict) -> str:
    error = extract_fex_block(response, "FEXErr")
    if not isinstance(error, dict):
        return ""
    try:
        code = int(error.get("ErrCode") or 0)
    except (TypeError, ValueError):
        code = -1
    message = " ".join(str(error.get("ErrMsg") or error.get("Errmsg") or "").split())
    return "" if code == 0 else f"Código {code}: {message or 'error informado por ARCA'}"


def validate_export_invoice_request(payload: dict, *, require_sequence: bool = False) -> dict:
    """Validate a WSFEX Cmp payload for a service-export Factura E.

    Numbering (Id and Cbte_nro) is assigned by the authorization service after
    obtaining the WSFEX sequence under the durable issuance lock.
    """
    if not isinstance(payload, dict):
        raise FiscalAuthorizationError("La solicitud de Factura E debe ser un objeto.")
    cmp = payload.get("Cmp", payload)
    if not isinstance(cmp, dict):
        raise FiscalAuthorizationError("Falta la estructura Cmp de WSFEXv1.")

    try:
        cbte_type = _int(cmp.get("Cbte_Tipo"), "Cbte_Tipo", minimum=1, maximum=99)
        export_type = _int(cmp.get("Tipo_expo"), "Tipo_expo", minimum=1, maximum=4)
        pos_number = _int(cmp.get("Punto_vta"), "Punto_vta", minimum=1, maximum=99998)
        destination = _int(cmp.get("Dst_cmp"), "Dst_cmp", minimum=1, maximum=999)
        language = _int(cmp.get("Idioma_cbte"), "Idioma_cbte", minimum=1, maximum=3)
    except FiscalAuthorizationError:
        raise

    if cbte_type != 19:
        raise FiscalAuthorizationError("Esta etapa de WSFEXv1 admite Factura E (tipo 19), no notas de débito o crédito.")
    if export_type != 2:
        raise FiscalAuthorizationError("Esta etapa admite exportación de servicios (Tipo_expo=2). Bienes y otros conceptos requieren reglas adicionales.")
    if require_sequence and ("Id" not in cmp or "Cbte_nro" not in cmp):
        raise FiscalAuthorizationError("La solicitud WSFEXv1 debe incluir Id y Cbte_nro reservados antes de autorizar.")
    if "Id" in cmp:
        _int(cmp.get("Id"), "Id", minimum=1, maximum=999999999999999)
    if "Cbte_nro" in cmp:
        _int(cmp.get("Cbte_nro"), "Cbte_nro", minimum=1, maximum=99999999)

    normalized = dict(cmp)
    normalized["Cbte_Tipo"] = cbte_type
    normalized["Tipo_expo"] = export_type
    normalized["Punto_vta"] = pos_number
    normalized["Dst_cmp"] = destination
    normalized["Idioma_cbte"] = language
    normalized["Permiso_existente"] = str(cmp.get("Permiso_existente") or "").strip().upper()
    if normalized["Permiso_existente"]:
        raise FiscalAuthorizationError(
            "Para exportación de servicios (Tipo_expo=2), Permiso_existente y Permisos deben permanecer vacíos."
        )
    if cmp.get("Permisos") not in (None, "", [], {}):
        raise FiscalAuthorizationError(
            "Para exportación de servicios (Tipo_expo=2), no se admiten permisos aduaneros en esta etapa."
        )

    for field, max_length in (
        ("Cliente", 200),
        ("Domicilio_cliente", 300),
        ("Id_impositivo", 20),
        ("Forma_pago", 50),
        ("Obs", 1000),
        ("Obs_comerciales", 4000),
    ):
        value = str(cmp.get(field) or "").strip()
        if field in {"Cliente", "Domicilio_cliente", "Forma_pago"} and not value:
            raise FiscalAuthorizationError(f"El campo {field} es obligatorio para Factura E de servicios.")
        if len(value) > max_length:
            raise FiscalAuthorizationError(f"El campo {field} supera el máximo de {max_length} caracteres.")
        if value or field in cmp:
            normalized[field] = value

    country_tax_id = str(cmp.get("Cuit_pais_cliente") or "").strip()
    foreign_tax_id = str(cmp.get("Id_impositivo") or "").strip()
    if not country_tax_id and not foreign_tax_id:
        raise FiscalAuthorizationError("Informá Cuit_pais_cliente o Id_impositivo del comprador del exterior.")
    if country_tax_id:
        normalized["Cuit_pais_cliente"] = _int(country_tax_id, "Cuit_pais_cliente", minimum=1, maximum=99999999999)

    currency = str(cmp.get("Moneda_Id") or "").strip().upper()
    if not 3 <= len(currency) <= 4 or not currency.isalnum():
        raise FiscalAuthorizationError("Moneda_Id debe ser un código de moneda ARCA de hasta cuatro caracteres.")
    normalized["Moneda_Id"] = currency
    if currency == "PES":
        if "CanMisMonExt" in cmp:
            raise FiscalAuthorizationError("CanMisMonExt no debe enviarse cuando Moneda_Id es PES.")
        rate = _decimal(cmp.get("Moneda_ctz", "1"), "Moneda_ctz", places=SIX_PLACES, minimum=Decimal("0.000001"))
        if rate != Decimal("1.000000"):
            raise FiscalAuthorizationError("Para moneda PES, Moneda_ctz debe ser 1.")
        normalized["Moneda_ctz"] = rate
    else:
        same_currency_payment = str(cmp.get("CanMisMonExt") or "").strip().upper()
        if same_currency_payment and same_currency_payment not in {"S", "N"}:
            raise FiscalAuthorizationError("CanMisMonExt solo admite S o N.")
        if same_currency_payment:
            normalized["CanMisMonExt"] = same_currency_payment
        if cmp.get("Moneda_ctz") not in (None, ""):
            normalized["Moneda_ctz"] = _decimal(cmp["Moneda_ctz"], "Moneda_ctz", places=SIX_PLACES, minimum=Decimal("0.000001"))
        elif same_currency_payment != "S":
            raise FiscalAuthorizationError("Para moneda extranjera informá Moneda_ctz o indicá CanMisMonExt=S cuando corresponda.")
        if normalized.get("Moneda_ctz") is not None and normalized["Moneda_ctz"] >= Decimal("10000"):
            raise FiscalAuthorizationError("Moneda_ctz supera el máximo de 4 enteros y 6 decimales permitido por ARCA.")

    date_value = str(cmp.get("Fecha_cbte") or "").strip()
    if len(date_value) != 8 or not date_value.isdigit():
        raise FiscalAuthorizationError("Fecha_cbte es obligatoria y debe tener formato AAAAMMDD.")
    from datetime import datetime
    try:
        datetime.strptime(date_value, "%Y%m%d")
    except ValueError as exc:
        raise FiscalAuthorizationError("Fecha_cbte no es una fecha válida.") from exc
    normalized["Fecha_cbte"] = date_value
    payment_date = str(cmp.get("Fecha_pago") or "").strip()
    if len(payment_date) != 8 or not payment_date.isdigit():
        raise FiscalAuthorizationError("Fecha_pago es obligatoria para exportación de servicios y debe tener formato AAAAMMDD.")
    try:
        parsed_payment_date = datetime.strptime(payment_date, "%Y%m%d")
    except ValueError as exc:
        raise FiscalAuthorizationError("Fecha_pago no es una fecha válida.") from exc
    if parsed_payment_date < datetime.strptime(date_value, "%Y%m%d"):
        raise FiscalAuthorizationError("Fecha_pago no puede ser anterior a Fecha_cbte.")
    normalized["Fecha_pago"] = payment_date

    total = _decimal(cmp.get("Imp_total"), "Imp_total", minimum=Decimal("0.01"))
    if total >= Decimal("100000000000.00"):
        raise FiscalAuthorizationError("Imp_total supera el máximo N13,2 permitido por ARCA.")
    normalized["Imp_total"] = total

    items_value = cmp.get("Items")
    items = items_value.get("Item") if isinstance(items_value, dict) else items_value
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not 1 <= len(items) <= 9999:
        raise FiscalAuthorizationError("Factura E debe contener entre 1 y 9999 ítems.")
    normalized_items = []
    sum_items = Decimal("0.00")
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise FiscalAuthorizationError(f"El ítem {index} no tiene un formato válido.")
        description = str(item.get("Pro_ds") or "").strip()
        if not description or len(description) > 4000:
            raise FiscalAuthorizationError(f"El ítem {index} requiere descripción de hasta 4000 caracteres.")
        unit = _int(item.get("Pro_umed"), f"Pro_umed del ítem {index}", minimum=0, maximum=99)
        line_total = _decimal(item.get("Pro_total_item"), f"Pro_total_item del ítem {index}", minimum=Decimal("0.00"))
        row = dict(item)
        row["Pro_ds"] = description
        row["Pro_umed"] = unit
        row["Pro_total_item"] = line_total
        if line_total >= Decimal("100000000000.00"):
            raise FiscalAuthorizationError(f"El total del ítem {index} supera el máximo N13,2 permitido por ARCA.")
        if item.get("Pro_qty") not in (None, ""):
            row["Pro_qty"] = _decimal(item["Pro_qty"], f"Pro_qty del ítem {index}", places=SIX_PLACES, minimum=Decimal("0.000001"))
        if item.get("Pro_precio_uni") not in (None, ""):
            row["Pro_precio_uni"] = _decimal(item["Pro_precio_uni"], f"Pro_precio_uni del ítem {index}", places=SIX_PLACES, minimum=Decimal("0.000000"))
        if item.get("Pro_bonificacion") not in (None, ""):
            row["Pro_bonificacion"] = _decimal(item["Pro_bonificacion"], f"Pro_bonificacion del ítem {index}", places=SIX_PLACES, minimum=Decimal("0.000000"))
        for numeric_field in ("Pro_qty", "Pro_precio_uni", "Pro_bonificacion"):
            numeric_value = row.get(numeric_field)
            if numeric_value is not None and numeric_value >= Decimal("1000000"):
                raise FiscalAuthorizationError(f"{numeric_field} del ítem {index} supera el máximo N12,6 permitido por ARCA.")
        if unit in {0, 97, 99} and any(row.get(field) not in (None, Decimal("0.000000")) for field in ("Pro_qty", "Pro_precio_uni", "Pro_bonificacion")):
            raise FiscalAuthorizationError(f"Para la unidad ARCA {unit}, la cantidad, el precio unitario y la bonificación deben ser cero u omitirse.")
        if row.get("Pro_qty") is not None and row.get("Pro_precio_uni") is not None:
            expected = (
                row["Pro_qty"] * row["Pro_precio_uni"] - row.get("Pro_bonificacion", Decimal("0"))
            ).quantize(CENT, rounding=ROUND_HALF_UP)
            if abs(expected - line_total) > Decimal("0.01"):
                raise FiscalAuthorizationError(f"El total del ítem {index} no coincide con cantidad × precio menos bonificación.")
        sum_items += line_total
        normalized_items.append(row)
    tolerance = max(Decimal("0.01") * len(items), total * Decimal("0.0001"))
    if abs(sum_items - total) > tolerance:
        raise FiscalAuthorizationError("Imp_total no coincide con la suma de Pro_total_item.")
    normalized["Items"] = {"Item": normalized_items}
    normalized["Imp_total"] = total
    return normalized


class WSFEXv1Client:
    """Minimal WSFEXv1 SOAP client. It never falls back to WSFEv1."""

    def __init__(self, *, environment: str, session=None, timeout=(5, 45)):
        endpoint = WSFEX_ENDPOINTS.get((environment or "").lower())
        if endpoint is None:
            raise ValueError("Ambiente WSFEXv1 no permitido.")
        self.endpoint = endpoint
        self.session = session or requests.Session()
        self.timeout = timeout

    def call(self, method: str, *, arguments: dict | None = None):
        if not method or not method.replace("_", "").isalnum():
            raise ValueError("Método WSFEXv1 inválido.")
        ET.register_namespace("soap", SOAP_ENV)
        ET.register_namespace("", WSFEX_NS)
        envelope = ET.Element(f"{{{SOAP_ENV}}}Envelope")
        ET.SubElement(envelope, f"{{{SOAP_ENV}}}Header")
        body = ET.SubElement(envelope, f"{{{SOAP_ENV}}}Body")
        operation = ET.SubElement(body, f"{{{WSFEX_NS}}}{method}")
        for key, value in (arguments or {}).items():
            _append_value(operation, str(key), value)
        body_bytes = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{WSFEX_NS}{method}"',
            "User-Agent": "StockArMobile-ARCA-Gateway/1.0",
        }
        try:
            response = self.session.post(self.endpoint, data=body_bytes, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except requests.RequestException as exc:
            raise FiscalTransportError(f"No se pudo contactar WSFEXv1 durante {method}.") from exc
        except ET.ParseError as exc:
            raise FiscalTransportError("WSFEXv1 devolvió una respuesta XML inválida.") from exc

        fault = next((node.text for node in root.iter() if _local_name(node.tag).casefold() == "faultstring" and node.text), None)
        if fault:
            raise FiscalAuthorizationError(f"WSFEXv1 rechazó {method}: {fault[:300]}")
        expected = method + "Result"
        for node in root.iter():
            if _local_name(node.tag) == expected:
                value = _to_value(node)
                if not isinstance(value, dict):
                    raise FiscalTransportError(f"WSFEXv1 devolvió un resultado incompleto para {method}.")
                return value
        raise FiscalTransportError(f"WSFEXv1 no devolvió el resultado esperado para {method}.")

    @staticmethod
    def _format_remote_error(response: dict) -> str:
        return _fex_error_message(response)

    def _checked_call(self, method: str, *, arguments: dict | None = None) -> dict:
        result = self.call(method, arguments=arguments)
        diagnostic = _fex_error_message(result)
        if diagnostic:
            raise FiscalAuthorizationError(f"WSFEXv1 rechazó {method}. Diagnóstico de ARCA: {diagnostic}.")
        return result

    def dummy(self) -> dict:
        return self._checked_call("FEXDummy")

    def last_request_id(self, *, auth: dict) -> int:
        response = self._checked_call("FEXGetLast_ID", arguments={"Auth": auth})
        result = extract_fex_block(response, "FEXResultGet") or {}
        if not isinstance(result, dict):
            raise FiscalAuthorizationError("WSFEXv1 no devolvió FEXResultGet para recuperar el último Id.")
        return _int(result.get("Id"), "Id último de WSFEX", minimum=0, maximum=999999999999998)

    def last_authorized(self, *, auth: dict, pos_number: int, cbte_type: int = 19) -> int:
        auth_payload = dict(auth)
        auth_payload.update({
            "Pto_venta": int(pos_number),
            "Cbte_Tipo": int(cbte_type),
        })
        response = self._checked_call("FEXGetLast_CMP", arguments={
            "Auth": auth_payload,
        })
        result = extract_fex_block(response, "FEXResult_LastCMP") or {}
        if not isinstance(result, dict):
            raise FiscalAuthorizationError("WSFEXv1 no devolvió FEXResult_LastCMP.")
        return _int(result.get("Cbte_nro"), "último comprobante exportación", minimum=0, maximum=99999998)

    def request_cae(self, *, auth: dict, cmp: dict) -> dict:
        normalized = validate_export_invoice_request(cmp, require_sequence=True)
        return self.call("FEXAuthorize", arguments={"Auth": auth, "Cmp": normalized})

    def consult_document(self, *, auth: dict, pos_number: int, cbte_type: int, cbte_number: int) -> dict:
        return self.call("FEXGetCMP", arguments={
            "Auth": auth,
            "Cmp": {
                "Cbte_Tipo": int(cbte_type),
                "Punto_vta": int(pos_number),
                "Cbte_nro": int(cbte_number),
            },
        })

    def available_points(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_PtoVenta", arguments={"Auth": auth})

    def available_currencies(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_MON", arguments={"Auth": auth})

    def available_countries(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_DST_pais", arguments={"Auth": auth})

    def available_export_types(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_Tipo_Expo", arguments={"Auth": auth})

    def available_units(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_UMed", arguments={"Auth": auth})

    def available_languages(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_Idiomas", arguments={"Auth": auth})

    def available_foreign_tax_ids(self, *, auth: dict) -> dict:
        return self._checked_call("FEXGetPARAM_DST_CUIT", arguments={"Auth": auth})

    def available_currencies_with_quote(self, *, auth: dict, quote_date: str) -> dict:
        raw_date = str(quote_date or "").strip()
        if len(raw_date) != 8 or not raw_date.isdigit():
            raise FiscalAuthorizationError("La fecha de cotización ARCA debe tener formato AAAAMMDD.")
        return self._checked_call("FEXGetPARAM_MON_CON_COTIZACION", arguments={
            "Auth": auth, "Fecha": raw_date,
        })

    def available_currency_quote(self, *, auth: dict, currency_code: str, quote_date: str) -> dict:
        """Return ARCA's orientative currency quote for FEX validation (1667).

        FchCotiz is optional and, when supplied, must use YYYY-MM-DD.
        """
        code = str(currency_code or "").strip().upper()
        if len(code) != 3 or not code.isalnum():
            raise FiscalAuthorizationError("Mon_id debe ser un código de moneda ARCA de tres caracteres.")
        raw_date = str(quote_date or "").strip()
        if len(raw_date) == 8 and raw_date.isdigit():
            raw_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
        if raw_date and (len(raw_date) != 10 or raw_date[4] != "-" or raw_date[7] != "-"):
            raise FiscalAuthorizationError("FchCotiz debe tener formato YYYY-MM-DD.")
        arguments = {"Auth": auth, "Mon_id": code}
        if raw_date:
            arguments["FchCotiz"] = raw_date
        return self._checked_call("FEXGetPARAM_Ctz", arguments=arguments)
