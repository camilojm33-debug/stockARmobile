"""Small SOAP 1.1 client for the ARCA WSFEv1 business service."""
from __future__ import annotations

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
        total = Decimal(str(row["ImpTotal"]))
        components = sum(Decimal(str(row[key])) for key in ("ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib"))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise FiscalAuthorizationError("Los importes del comprobante no son números decimales válidos.") from exc
    if total < 0 or any(Decimal(str(row[k])) < 0 for k in ("ImpTotConc", "ImpNeto", "ImpOpEx", "ImpIVA", "ImpTrib")):
        raise FiscalAuthorizationError("Los importes del comprobante no pueden ser negativos.")
    if abs(total - components) > Decimal("0.02"):
        raise FiscalAuthorizationError("El total no coincide con la suma de conceptos, neto, exento, IVA y tributos.")
    return {"FeCabReq": dict(header), "FeDetReq": {"FECAEDetRequest": [dict(row)]}}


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
        envelope = ET.Element(f"{{{SOAP_ENV}}}Envelope")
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

    def available_points(self, *, auth: dict) -> dict:
        return self.call("FEParamGetPtosVenta", arguments={"Auth": auth})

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
