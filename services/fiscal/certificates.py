"""X.509 certificate inspection and certificate/private-key matching."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import re

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from .exceptions import FiscalCredentialError


_CUIT_PATTERN = re.compile(r"(?<!\d)(\d{2})\D?(\d{8})\D?(\d)(?!\d)")


def normalize_cuit(value: str | int | None) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) != 11:
        raise FiscalCredentialError("La CUIT debe contener exactamente 11 dígitos.")
    return digits


def _certificate_cuit(cert: x509.Certificate) -> str:
    candidates = [cert.subject.rfc4514_string()]
    candidates.extend(attribute.value for attribute in cert.subject)
    for candidate in candidates:
        match = _CUIT_PATTERN.search(str(candidate))
        if match:
            return "".join(match.groups())
    raise FiscalCredentialError("El certificado no contiene una CUIT identificable en su titular (subject).")


def inspect_certificate(
    certificate_pem: str | bytes,
    private_key_pem: str | bytes,
    *,
    expected_cuit: str,
) -> dict:
    """Validate certificate dates, CUIT identity and matching private key.

    Encrypted private keys are intentionally rejected: passphrases are not
    stored by this service and must never be persisted in tenant preferences.
    """
    cert_bytes = certificate_pem.encode("utf-8") if isinstance(certificate_pem, str) else bytes(certificate_pem)
    key_bytes = private_key_pem.encode("utf-8") if isinstance(private_key_pem, str) else bytes(private_key_pem)
    if len(cert_bytes) > 128 * 1024 or len(key_bytes) > 128 * 1024:
        raise FiscalCredentialError("El certificado o la clave privada superan el tamaño permitido.")
    try:
        cert = x509.load_pem_x509_certificate(cert_bytes)
    except Exception as exc:
        raise FiscalCredentialError("El certificado debe ser PEM X.509 válido.") from exc
    try:
        private_key = serialization.load_pem_private_key(key_bytes, password=None)
    except (TypeError, ValueError) as exc:
        raise FiscalCredentialError("La clave privada no es PEM válida o está cifrada con contraseña. No se almacena ninguna contraseña.") from exc

    cert_public = cert.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_public = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if cert_public != key_public:
        raise FiscalCredentialError("El certificado y la clave privada no corresponden al mismo par criptográfico.")

    now = datetime.now(timezone.utc)
    not_before = cert.not_valid_before_utc
    not_after = cert.not_valid_after_utc
    if now < not_before:
        raise FiscalCredentialError("El certificado todavía no está vigente.")
    if now >= not_after:
        raise FiscalCredentialError("El certificado está vencido.")

    certificate_cuit = _certificate_cuit(cert)
    if certificate_cuit != normalize_cuit(expected_cuit):
        raise FiscalCredentialError("La CUIT titular del certificado no coincide con la CUIT que debe autenticar esta conexión.")

    return {
        "certificate_pem": cert_bytes,
        "private_key_pem": key_bytes,
        "fingerprint": cert.fingerprint(__import__("cryptography").hazmat.primitives.hashes.SHA256()).hex(),
        "subject": cert.subject.rfc4514_string()[:500],
        "cuit": certificate_cuit,
        "serial": str(cert.serial_number),
        "not_before": not_before.replace(tzinfo=None),
        "not_after": not_after.replace(tzinfo=None),
    }
