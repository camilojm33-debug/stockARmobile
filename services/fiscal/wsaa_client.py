"""ARCA WSAA LoginCms client using an X.509 certificate and matching private key."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import base64
import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import requests
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .exceptions import FiscalAuthorizationError, FiscalCredentialError, FiscalTransportError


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


def _write_private_file(path: str, content: bytes) -> None:
    """Create a private temporary file without exposing key material to other users."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)


def sign_tra_cms(tra_xml: bytes, certificate_pem: bytes, private_key_pem: bytes) -> bytes:
    """Create the attached CMS SignedData required by WSAA (SHA1+RSA).

    The cryptography PKCS7 builder no longer permits SHA-1 for new signatures.
    ARCA's WSAA technical specification still mandates SHA1+RSA for the TRA,
    so OpenSSL's CMS command is used directly. All inputs live in a private,
    short-lived directory and command output is never logged.
    """
    try:
        certificate = x509.load_pem_x509_certificate(certificate_pem)
        private_key = serialization.load_pem_private_key(private_key_pem, password=None)
        certificate_public_key = certificate.public_key()
        if not isinstance(private_key, rsa.RSAPrivateKey) or not isinstance(certificate_public_key, rsa.RSAPublicKey):
            raise ValueError("WSAA exige una pareja de claves RSA.")
        public_format = serialization.PublicFormat.SubjectPublicKeyInfo
        encoding = serialization.Encoding.DER
        cert_public_bytes = certificate_public_key.public_bytes(encoding, public_format)
        key_public_bytes = private_key.public_key().public_bytes(encoding, public_format)
        if cert_public_bytes != key_public_bytes:
            raise ValueError("El certificado y la clave privada no corresponden.")

        openssl = shutil.which("openssl")
        if not openssl:
            raise FileNotFoundError("No está disponible el ejecutable OpenSSL.")

        with tempfile.TemporaryDirectory(prefix="stockarmobile-wsaa-") as directory:
            os.chmod(directory, 0o700)
            tra_path = os.path.join(directory, "request.xml")
            certificate_path = os.path.join(directory, "certificate.pem")
            key_path = os.path.join(directory, "private-key.pem")
            cms_path = os.path.join(directory, "request.cms")

            _write_private_file(tra_path, tra_xml)
            _write_private_file(certificate_path, certificate_pem)
            _write_private_file(key_path, private_key_pem)

            result = subprocess.run(
                [
                    openssl,
                    "cms",
                    "-sign",
                    "-in",
                    tra_path,
                    "-signer",
                    certificate_path,
                    "-inkey",
                    key_path,
                    "-md",
                    "sha1",
                    "-nodetach",
                    "-binary",
                    "-outform",
                    "DER",
                    "-out",
                    cms_path,
                ],
                check=False,
                capture_output=True,
                timeout=20,
                shell=False,
            )
            if result.returncode != 0:
                raise ValueError("OpenSSL no pudo construir el CMS solicitado por WSAA.")
            with open(cms_path, "rb") as signed_file:
                cms = signed_file.read()
            if not cms:
                raise ValueError("OpenSSL generó un CMS vacío.")
            return cms
    except FiscalCredentialError:
        raise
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
            "SOAPAction": '""',
            "User-Agent": "StockArMobile-ARCA-Gateway/1.0",
        }
        environment_key = (environment or "").strip().lower()
        service_key = (service or "").strip().lower()
        try:
            response = self.session.post(endpoint, data=payload, headers=headers, timeout=self.timeout)
        except requests.Timeout as exc:
            raise FiscalTransportError(
                f"Se agotó el tiempo de espera al contactar WSAA para el servicio "
                f"'{service_key}' en {environment_key}."
            ) from exc
        except requests.SSLError as exc:
            raise FiscalTransportError(
                f"Falló la negociación TLS con WSAA para el servicio "
                f"'{service_key}' en {environment_key}."
            ) from exc
        except requests.ConnectionError as exc:
            raise FiscalTransportError(
                f"No se pudo establecer la conexión de red con WSAA para el servicio "
                f"'{service_key}' en {environment_key}. Revisá la disponibilidad del endpoint."
            ) from exc
        except requests.RequestException as exc:
            raise FiscalTransportError(
                f"Falló la solicitud HTTPS a WSAA para el servicio "
                f"'{service_key}' en {environment_key}."
            ) from exc

        status_code = int(getattr(response, "status_code", 200) or 200)
        try:
            # ARCA can return a SOAP Fault with a non-2xx HTTP status.
            # Parse the SOAP body before classifying the HTTP status so the
            # operator sees the actual rejection instead of a false
            # "could not contact WSAA" diagnosis. Never persist or log the body.
            outer = ET.fromstring(response.content)
        except ET.ParseError as exc:
            if status_code >= 400:
                raise FiscalTransportError(
                    f"WSAA respondió HTTP {status_code} al solicitar el ticket "
                    f"'{service_key}' en {environment_key}; la respuesta no contenía "
                    "un diagnóstico SOAP legible."
                ) from exc
            raise FiscalTransportError(
                f"WSAA devolvió una respuesta XML inválida para el servicio "
                f"'{service_key}' en {environment_key}."
            ) from exc

        fault = _find_text(outer, "faultstring") or _find_text(outer, "Text")
        if fault:
            guidance = ""
            if service_key == "wsfex":
                guidance = (
                    " Verificá que el certificado esté asociado en ARCA al servicio "
                    "'Factura Electrónica de exportación' (service 'wsfex') para el "
                    "mismo ambiente; en modalidad delegada, la autorización debe "
                    "incluir la CUIT emisora."
                )
            raise FiscalAuthorizationError(
                f"WSAA rechazó el ticket para el servicio '{service_key}' "
                f"en {environment_key}: {fault[:300]}.{guidance}"
            )
        if status_code >= 400:
            raise FiscalTransportError(
                f"WSAA respondió HTTP {status_code} al solicitar el ticket "
                f"'{service_key}' en {environment_key}."
            )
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
