"""ARCA WSAA LoginCms client using an X.509 certificate and matching private key."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import base64
import xml.etree.ElementTree as ET

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7

from .exceptions import FiscalCredentialError, FiscalTransportError


WSAA_ENDPOINTS = {
    "homologacion": "https://wsaahomo.afip.gov.ar/ws/services/LoginCms",
    "produccion": "https://wsaa.afip.gov.ar/ws/services/LoginCms",
}
SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
WSAA_NS = "http://wsaa.view.sua.dvadac.desein.afip.gov"


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def _find_text(root: ET.Element, wanted: str) -> str | None:
    for node in root.iter():
        if _local_name(node.tag).casefold() == wanted.casefold() and node.text:
            return node.text.strip()
    return None


def build_tra(service: str, *, now: datetime | None = None) -> bytes:
    service = (service or "").strip()
    if not service or len(service) > 64 or any(ch in service for ch in "<>&"):
        raise ValueError("Nombre de servicio WSAA inválido.")
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    generated = (moment - timedelta(minutes=5)).astimezone(timezone.utc)
    expires = (moment + timedelta(minutes=10)).astimezone(timezone.utc)
    root = ET.Element("loginTicketRequest", version="1.0")
    header = ET.SubElement(root, "header")
    ET.SubElement(header, "uniqueId").text = str(int(moment.timestamp()))
    ET.SubElement(header, "generationTime").text = generated.isoformat(timespec="seconds")
    ET.SubElement(header, "expirationTime").text = expires.isoformat(timespec="seconds")
    ET.SubElement(root, "service").text = service
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def sign_tra_cms(tra_xml: bytes, certificate_pem: bytes, private_key_pem: bytes) -> bytes:
    try:
        certificate = x509.load_pem_x509_certificate(certificate_pem)
        private_key = serialization.load_pem_private_key(private_key_pem, password=None)
        # ARCA's current WSAA technical specification explicitly requires
        # CMS SignedData with SHA1+RSA for the TRA signature. This protocol
        # requirement is separate from TLS and the certificate's own signature.
        cms = (
            pkcs7.PKCS7SignatureBuilder()
            .set_data(tra_xml)
            .add_signer(certificate, private_key, hashes.SHA1())
            .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary])
        )
        return cms
    except Exception as exc:
        raise FiscalCredentialError("No se pudo firmar el TRA de WSAA con el certificado cargado.") from exc


class WSAAClient:
    def __init__(self, *, session=None, timeout=(5, 30)):
        self.session = session or requests.Session()
        self.timeout = timeout

    def login(self, *, certificate_pem: bytes, private_key_pem: bytes, environment: str, service: str = "wsfe") -> dict:
        endpoint = WSAA_ENDPOINTS.get((environment or "").lower())
        if endpoint is None:
            raise ValueError("Ambiente WSAA no permitido.")
        tra = build_tra(service)
        cms = sign_tra_cms(tra, certificate_pem, private_key_pem)
        envelope = ET.Element(f"{{{SOAP_ENV}}}Envelope")
        body = ET.SubElement(envelope, f"{{{SOAP_ENV}}}Body")
        operation = ET.SubElement(body, f"{{{WSAA_NS}}}loginCms")
        ET.SubElement(operation, f"{{{WSAA_NS}}}in0").text = base64.b64encode(cms).decode("ascii")
        payload = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": '"loginCms"',
            "User-Agent": "StockArMobile-ARCA-Gateway/1.0",
        }
        try:
            response = self.session.post(endpoint, data=payload, headers=headers, timeout=self.timeout)
            response.raise_for_status()
            outer = ET.fromstring(response.content)
        except requests.RequestException as exc:
            raise FiscalTransportError("No se pudo contactar WSAA. No se guardó ni registró el contenido de la solicitud.") from exc
        except ET.ParseError as exc:
            raise FiscalTransportError("WSAA devolvió una respuesta XML inválida.") from exc

        fault = _find_text(outer, "faultstring") or _find_text(outer, "Text")
        if fault:
            raise FiscalTransportError(f"WSAA rechazó la autenticación: {fault[:300]}")
        result_xml = _find_text(outer, "loginCmsReturn")
        if not result_xml:
            raise FiscalTransportError("WSAA no devolvió loginCmsReturn.")
        try:
            result = ET.fromstring(result_xml.encode("utf-8"))
        except ET.ParseError as exc:
            raise FiscalTransportError("WSAA devolvió un ticket XML inválido.") from exc
        token = _find_text(result, "token")
        sign = _find_text(result, "sign")
        expires_raw = _find_text(result, "expirationTime")
        if not token or not sign or not expires_raw:
            raise FiscalTransportError("El ticket WSAA está incompleto.")
        try:
            expires = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
            if expires.tzinfo is not None:
                expires = expires.astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError as exc:
            raise FiscalTransportError("WSAA devolvió una fecha de expiración inválida.") from exc
        if expires <= datetime.now(timezone.utc).replace(tzinfo=None):
            raise FiscalTransportError("WSAA devolvió un ticket vencido.")
        return {"token": token, "sign": sign, "expires_at": expires}
