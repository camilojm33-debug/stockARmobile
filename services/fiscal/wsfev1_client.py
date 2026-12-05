"""Small SOAP 1.1 client for the ARCA WSFEv1 business service."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import xml.etree.ElementTree as ET

import requests

from .exceptions import FiscalAuthorizationError, FiscalTransportError


WSFE_ENDPOINTS = {
    "homologacion": "https://wswhomo.afip.gov.ar/wsfev1/service.asmx",
    "produccion": "https://servicios1.afip.gov.ar/wsfev1/service.asmx",
}
SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
WSFE_NS = "http://ar.gov.afip.dif.FEV1/"
WSFE_DETAIL_FIELDS = (
    "Concepto", "DocTipo", "DocNro", "CbteDesde", "CbteHasta", "CbteFch",
    "ImpTotal", "ImpTotConc", "ImpNeto", "ImpOpEx", "ImpTrib", "ImpIVA",
    "FchServDesde", "FchServHasta", "FchVtoPago", "MonId", "MonCotiz",
    "CanMisMonExt", "CondicionIVAReceptorId", "CbtesAsoc", "Tributos", "Iva",
    "Opcionales", "Compradores", "PeriodoAsoc", "Actividades",
)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def _append_value(parent: ET.Element, name: str, value):
    if value is None:
        return
    if isinstance(value, dict):
        node = ET.SubElement(parent, name)
        for child_name, child_value in value.items():
            _append_value(node, str(child_name), child_value)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _append_value(parent, name, item)
        return
    node = ET.SubElement(parent, name)
    if isinstance(value, bool):
        node.text = "true" if value else "false"
    elif isinstance(value, Decimal):
        node.text = format(value, "f")
    else:
        node.text = str(value)


def _to_value(node: ET.Element):
    children = list(node)
    if not children:
        return (node.text or "").strip()
    result = {}
    for child in children:
        key = _local_name(child.tag)
        value = _to_value(child)
        if key in result:
            if not isinstance(result[key], list):
                result[key] = [result[key]]
            result[key].append(value)
        else:
            result[key] = value
    return result


def validate_invoice_request(payload: dict) -> dict:
    """Validate the single-invoice WSFEv1 envelope before any remote request."""
    if not isinstance(payload, dict):
        raise FiscalAuthorizationError("El pedido fiscal debe ser un objeto.")
    header = payload.get("FeCabReq")
    details = payload.get("FeDetReq")
    if not isinstance(header, dict) or not isinstance(details, dict):
        raise FiscalAuthorizationError("Faltan FeCabReq o FeDetReq.")
    try:
        count = int(header.get("CantReg", 0))
    except (ValueError, TypeError):
        count = 0
    detail_rows = details.get("FECAEDetRequest")
    if not isinstance(detail_rows, list):
        detail_rows = [detail_rows] if isinstance(detail_rows, dict) else []
    if count != 1 or len(detail_rows) != 1:
        raise FiscalAuthorizationError("Por seguridad, cada solicitud autoriza exactamente un comprobante.")
    row = detail_rows[0]
    required = ("Concepto", "DocTipo", "DocNro", "CbteDesde", "CbteHasta", "CbteFch", "ImpTotal", "ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib", "MonId", "MonCotiz", "CondicionIVAReceptorId")
    missing = [field for field in required if row.get(field) in (None, "")]
    if missing:
        raise FiscalAuthorizationError("Faltan campos obligatorios del comprobante: " + ", ".join(missing))
    try:
        amount_fields = ("ImpTotal", "ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib", "MonCotiz")
        amounts = {key: Decimal(str(row[key])) for key in amount_fields}
        components = sum(amounts[key] for key in ("ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib"))
        cbte_from = int(row["CbteDesde"])
        cbte_to = int(row["CbteHasta"])
        iva_condition = int(row["CondicionIVAReceptorId"])
    except (InvalidOperation, ValueError, TypeError, KeyError) as exc:
        raise FiscalAuthorizationError("Los importes, numeración o condición IVA del comprobante no son válidos.") from exc
    if any(not value.is_finite() for value in amounts.values()):
        raise FiscalAuthorizationError("Los importes y la cotización deben ser valores decimales finitos.")
    if any(value < 0 for value in amounts.values()) or amounts["MonCotiz"] <= 0:
        raise FiscalAuthorizationError("Los importes no pueden ser negativos y la cotización debe ser positiva.")
    if cbte_from < 1 or cbte_to != cbte_from:
        raise FiscalAuthorizationError("Una solicitud debe identificar un único número de comprobante positivo.")
    if iva_condition <= 0:
        raise FiscalAuthorizationError("CondicionIVAReceptorId debe ser un código positivo.")
    try:
        concept = int(row["Concepto"])
        document_type = int(row["DocTipo"])
        document_number = int(row["DocNro"])
        datetime.strptime(str(row["CbteFch"]), "%Y%m%d")
    except (TypeError, ValueError) as exc:
        raise FiscalAuthorizationError("Concepto, documento del receptor o fecha del comprobante no tienen un formato válido.") from exc
    if concept not in {1, 2, 3}:
        raise FiscalAuthorizationError("Concepto debe ser 1 (productos), 2 (servicios) o 3 (productos y servicios).")
    if document_type not in {80, 86, 87, 96, 99} or document_number < 0:
        raise FiscalAuthorizationError("El tipo y número de documento del receptor no son válidos.")
    if document_type == 99 and document_number != 0:
        raise FiscalAuthorizationError("Para Consumidor Final sin identificación, DocNro debe ser 0.")
    if document_type in {80, 86, 87} and len(str(document_number)) != 11:
        raise FiscalAuthorizationError("CUIT, CUIL y CDI deben tener 11 dígitos.")
    if document_type == 96 and not 7 <= len(str(document_number)) <= 8:
        raise FiscalAuthorizationError("El DNI debe tener 7 u 8 dígitos.")
    cbte_type = int(header.get("CbteTipo") or 0)
    if cbte_type not in {1, 2, 3, 6, 7, 8, 11, 12, 13}:
        raise FiscalAuthorizationError("Esta integración admite Facturas y Notas de Crédito/Débito A, B o C.")
    if concept in {2, 3}:
        for field in ("FchServDesde", "FchServHasta", "FchVtoPago"):
            try:
                datetime.strptime(str(row.get(field) or ""), "%Y%m%d")
            except ValueError as exc:
                raise FiscalAuthorizationError(f"{field} es obligatorio y debe tener formato YYYYMMDD para conceptos de servicios.") from exc
    if abs(amounts["ImpTotal"] - components) > Decimal("0.02"):
        raise FiscalAuthorizationError("El total no coincide con la suma de conceptos, neto, exento, IVA y tributos.")

    def rows_from(container, collection_name):
        if not isinstance(container, dict):
            return []
        value = container.get(collection_name)
        if isinstance(value, dict):
            return [value]
        return value if isinstance(value, list) else []

    document_type = int(header.get("CbteTipo"))
    note_association_types = {2: 1, 3: 1, 7: 6, 8: 6, 12: 11, 13: 11}
    if document_type in note_association_types:
        associated_rows = rows_from(row.get("CbtesAsoc"), "CbteAsoc")
        if len(associated_rows) != 1:
            raise FiscalAuthorizationError("Cada nota debe identificar exactamente un comprobante original autorizado.")
        associated = associated_rows[0]
        required_association = ("Tipo", "PtoVta", "Nro", "Cuit", "CbteFch")
        if any(associated.get(field) in (None, "") for field in required_association):
            raise FiscalAuthorizationError("El comprobante asociado requiere tipo, punto de venta, número, CUIT y fecha.")
        try:
            if int(associated["Tipo"]) != note_association_types[document_type]:
                raise FiscalAuthorizationError("La nota debe estar asociada a una factura de la misma clase A, B o C.")
            if int(associated["PtoVta"]) < 1 or int(associated["Nro"]) < 1:
                raise FiscalAuthorizationError("El punto de venta y número del comprobante asociado deben ser positivos.")
            associated_cuit = str(associated["Cuit"])
            if len(associated_cuit) != 11 or not associated_cuit.isascii() or not associated_cuit.isdigit():
                raise FiscalAuthorizationError("La CUIT del comprobante asociado no es válida.")
            datetime.strptime(str(associated["CbteFch"]), "%Y%m%d")
        except (TypeError, ValueError) as exc:
            if isinstance(exc, FiscalAuthorizationError):
                raise
            raise FiscalAuthorizationError("Los datos del comprobante asociado no son válidos.") from exc
        if amounts["ImpTotal"] <= 0:
            raise FiscalAuthorizationError("Una nota de crédito o débito debe tener un importe total positivo.")
    elif row.get("CbtesAsoc"):
        raise FiscalAuthorizationError("Las facturas de este flujo no admiten asociaciones de comprobantes.")
    iva_rows = rows_from(row.get("Iva"), "AlicIva")
    if document_type in {11, 12, 13}:
        if iva_rows or amounts["ImpIVA"] != 0 or amounts["ImpOpEx"] != 0 or amounts["ImpTotConc"] != 0:
            raise FiscalAuthorizationError("Los comprobantes clase C exigen ImpIVA, ImpOpEx e ImpTotConc en cero y no admiten detalle Iva.")
        if abs(amounts["ImpTotal"] - (amounts["ImpNeto"] + amounts["ImpTrib"])) > Decimal("0.02"):
            raise FiscalAuthorizationError("Para comprobantes clase C, ImpTotal debe coincidir con ImpNeto más tributos.")
    else:
        if amounts["ImpIVA"] > 0 and not iva_rows:
            raise FiscalAuthorizationError("ImpIVA es mayor que cero y falta el detalle Iva.AlicIva.")
        seen_rate_ids = set()
        try:
            iva_total = Decimal("0")
            for item in iva_rows:
                base = Decimal(str(item["BaseImp"]))
                tax = Decimal(str(item["Importe"]))
                rate_id = int(item["Id"])
                if (
                    not base.is_finite() or not tax.is_finite() or base <= 0 or tax < 0
                    or rate_id in seen_rate_ids
                ):
                    raise FiscalAuthorizationError("Cada alícuota IVA requiere Id único, BaseImp mayor a cero e Importe no negativo.")
                seen_rate_ids.add(rate_id)
                iva_total += tax
            if amounts["ImpIVA"] == 0 and iva_rows and seen_rate_ids != {3}:
                raise FiscalAuthorizationError("Cuando ImpIVA es cero, solo se admite el código ARCA de IVA 0% (Id 3).")
            if amounts["ImpIVA"] > 0 and 3 in seen_rate_ids:
                raise FiscalAuthorizationError("No mezcles la alícuota de IVA 0% con alícuotas positivas en el mismo desglose.")
        except (InvalidOperation, ValueError, TypeError, KeyError) as exc:
            if isinstance(exc, FiscalAuthorizationError):
                raise
            raise FiscalAuthorizationError("El detalle de alícuotas IVA contiene importes inválidos.") from exc
        if abs(iva_total - amounts["ImpIVA"]) > Decimal("0.02"):
            raise FiscalAuthorizationError("La suma de las alícuotas IVA no coincide con ImpIVA.")

    tribute_rows = rows_from(row.get("Tributos"), "Tributo")
    if amounts["ImpTrib"] > 0 and not tribute_rows:
        raise FiscalAuthorizationError("ImpTrib es mayor que cero y falta el detalle Tributos.Tributo.")
    try:
        tribute_total = Decimal("0")
        for item in tribute_rows:
            tax = Decimal(str(item["Importe"]))
            base = Decimal(str(item["BaseImp"]))
            rate = Decimal(str(item["Alic"]))
            if (
                not tax.is_finite() or not base.is_finite() or not rate.is_finite()
                or tax < 0 or base < 0 or rate < 0
                or item.get("Id") in (None, "") or item.get("Desc") in (None, "")
            ):
                raise FiscalAuthorizationError("Cada tributo requiere Id, Desc, BaseImp, Alic e Importe válidos.")
            tribute_total += tax
    except (InvalidOperation, ValueError, TypeError, KeyError) as exc:
        raise FiscalAuthorizationError("El detalle de tributos contiene importes inválidos.") from exc
    if abs(tribute_total - amounts["ImpTrib"]) > Decimal("0.02"):
        raise FiscalAuthorizationError("La suma de los tributos no coincide con ImpTrib.")
    unexpected = set(row) - set(WSFE_DETAIL_FIELDS)
    if unexpected:
        raise FiscalAuthorizationError("El pedido contiene campos WSFEv1 no admitidos: " + ", ".join(sorted(unexpected)))
    if set(header) != {"CantReg", "PtoVta", "CbteTipo"}:
        raise FiscalAuthorizationError("La cabecera WSFEv1 contiene campos faltantes o no admitidos.")
    ordered_header = {field: header[field] for field in ("CantReg", "PtoVta", "CbteTipo") if field in header}
    ordered_detail = {field: row[field] for field in WSFE_DETAIL_FIELDS if field in row}
    for container, row_name, fields in (
        ("Iva", "AlicIva", ("Id", "BaseImp", "Importe")),
        ("Tributos", "Tributo", ("Id", "Desc", "BaseImp", "Alic", "Importe")),
        ("CbtesAsoc", "CbteAsoc", ("Tipo", "PtoVta", "Nro", "Cuit", "CbteFch")),
    ):
        group = ordered_detail.get(container)
        if isinstance(group, dict) and row_name in group:
            if set(group) != {row_name}:
                raise FiscalAuthorizationError(f"El detalle {container} contiene campos no admitidos.")
            items = group[row_name]
            items = items if isinstance(items, list) else [items]
            if any(not isinstance(item, dict) or set(item) - set(fields) for item in items):
                raise FiscalAuthorizationError(f"El detalle {container} contiene campos no admitidos.")
            ordered_detail[container] = {row_name: [{field: item[field] for field in fields if field in item} for item in items]}
    return {"FeCabReq": ordered_header, "FeDetReq": {"FECAEDetRequest": [ordered_detail]}}


class WSFEv1Client:
    def __init__(self, *, environment: str, session=None, timeout=(5, 45)):
        endpoint = WSFE_ENDPOINTS.get((environment or "").lower())
        if endpoint is None:
            raise ValueError("Ambiente WSFEv1 no permitido.")
        self.endpoint = endpoint
        self.session = session or requests.Session()
        self.timeout = timeout

    def call(self, method: str, *, arguments: dict | None = None):
        if not method or not method.replace("_", "").isalnum():
            raise ValueError("Método WSFEv1 inválido.")
        ET.register_namespace("soap", SOAP_ENV)
        # Put the WSFE namespace as the default namespace on the operation so
        # its unprefixed descendants inherit the qualified form required by
        # the official SOAP 1.1 WSDL examples.
        ET.register_namespace("", WSFE_NS)
        envelope = ET.Element(f"{{{SOAP_ENV}}}Envelope")
        ET.SubElement(envelope, f"{{{SOAP_ENV}}}Header")
        body = ET.SubElement(envelope, f"{{{SOAP_ENV}}}Body")
        operation = ET.SubElement(body, f"{{{WSFE_NS}}}{method}")
        for key, value in (arguments or {}).items():
            _append_value(operation, str(key), value)
        payload = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{WSFE_NS}{method}"',
            "User-Agent": "StockArMobile-ARCA-Gateway/1.0",
        }
        try:
            response = self.session.post(self.endpoint, data=payload, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except requests.RequestException as exc:
            raise FiscalTransportError(f"No se pudo contactar WSFEv1 durante {method}.") from exc
        except ET.ParseError as exc:
            raise FiscalTransportError("WSFEv1 devolvió una respuesta XML inválida.") from exc

        fault = next((node.text for node in root.iter() if _local_name(node.tag).casefold() == "faultstring" and node.text), None)
        if fault:
            raise FiscalAuthorizationError(f"WSFEv1 rechazó {method}: {fault[:300]}")
        expected = method + "Result"
        for node in root.iter():
            if _local_name(node.tag) == expected:
                return _to_value(node)
        raise FiscalTransportError(f"WSFEv1 no devolvió el resultado esperado para {method}.")

    def dummy(self) -> dict:
        return self.call("FEDummy")

    @staticmethod
    def _format_remote_errors(errors) -> str:
        """Return a short, user-safe diagnostic from ARCA's structured Errors block."""
        if isinstance(errors, dict):
            rows = errors.get("Err", errors)
            rows = rows if isinstance(rows, list) else [rows]
        elif isinstance(errors, list):
            rows = errors
        else:
            rows = [errors]

        details = []
        for row in rows:
            if isinstance(row, dict):
                code = str(row.get("Code") or "").strip()
                message = str(row.get("Msg") or "").strip()
                if code and message:
                    detail = f"Código {code}: {message}"
                elif message:
                    detail = message
                elif code:
                    detail = f"Código {code}"
                else:
                    continue
            else:
                detail = str(row or "").strip()
            detail = " ".join(detail.split())
            if detail:
                details.append(detail[:240])
        return "; ".join(details[:3])

    def available_invoice_types(self, *, auth: dict) -> dict:
        """Validate WSFEv1 authorization with a catalogue query not tied to local POS data."""
        response = self.call("FEParamGetTiposCbte", arguments={"Auth": auth})
        if (
            not isinstance(response, dict)
            or response.get("Errors")
            or not isinstance(response.get("ResultGet"), dict)
        ):
            diagnostic = self._format_remote_errors(response.get("Errors")) if isinstance(response, dict) else ""
            suffix = f" Diagnóstico de ARCA: {diagnostic}." if diagnostic else ""
            raise FiscalAuthorizationError(
                "WSFEv1 no confirmó la consulta autenticada de tipos de comprobante." + suffix
            )
        return response

    @classmethod
    def is_empty_points_result_error(cls, error) -> bool:
        """602 is an empty FEParamGetPtosVenta result, not an authentication failure."""
        message = str(error or "")
        return "Código 602" in message and "FEParamGetPtosVenta" in message

    def available_points(self, *, auth: dict) -> dict:
        response = self.call("FEParamGetPtosVenta", arguments={"Auth": auth})
        if not isinstance(response, dict):
            raise FiscalAuthorizationError(
                "ARCA no confirmó la consulta de puntos de venta: WSFEv1 devolvió una respuesta incompleta."
            )

        errors = response.get("Errors")
        if errors:
            diagnostic = self._format_remote_errors(errors)
            suffix = f" Diagnóstico de ARCA: {diagnostic}." if diagnostic else " ARCA devolvió un bloque de errores sin detalle legible."
            raise FiscalAuthorizationError("ARCA no confirmó la consulta de puntos de venta." + suffix)

        if not isinstance(response.get("ResultGet"), dict):
            raise FiscalAuthorizationError(
                "ARCA no confirmó la consulta de puntos de venta: WSFEv1 no devolvió ResultGet. "
                "Revisá la autorización del servicio WSFE para el CUIT emisor y el ambiente de homologación."
            )
        return response

    def available_vat_rates(self, *, auth: dict) -> dict:
        return self.call("FEParamGetTiposIva", arguments={"Auth": auth})

    def receiver_iva_conditions(self, *, auth: dict, document_class: str) -> dict:
        normalized = (document_class or "").strip().upper()
        if normalized not in {"A", "B", "C", "M"}:
            raise ValueError("Clase de comprobante no válida para consultar condiciones IVA.")
        return self.call("FEParamGetCondicionIvaReceptor", arguments={
            "Auth": auth,
            "ClaseCmp": normalized,
        })

    def last_authorized(self, *, auth: dict, pos_number: int, cbte_tipo: int) -> dict:
        return self.call("FECompUltimoAutorizado", arguments={
            "Auth": auth, "PtoVta": int(pos_number), "CbteTipo": int(cbte_tipo),
        })

    def request_cae(self, *, auth: dict, payload: dict) -> dict:
        normalized = validate_invoice_request(payload)
        return self.call("FECAESolicitar", arguments={"Auth": auth, "FeCAEReq": normalized})

    def consult_document(self, *, auth: dict, pos_number: int, cbte_tipo: int, cbte_number: int) -> dict:
        return self.call("FECompConsultar", arguments={
            "Auth": auth,
            "FeCompConsReq": {
                "CbteTipo": int(cbte_tipo),
                "CbteNro": int(cbte_number),
                "PtoVta": int(pos_number),
            },
        })
