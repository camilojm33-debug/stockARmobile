"""Authenticated encryption for ARCA credentials and short-lived WSAA tickets."""
from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken

from .exceptions import FiscalConfigurationError, FiscalCredentialError


def _key_version() -> str:
    value = (os.environ.get("ARCA_CREDENTIALS_KEY_VERSION") or "v1").strip()
    if not value or not value.replace("_", "").isalnum():
        raise FiscalConfigurationError("ARCA_CREDENTIALS_KEY_VERSION tiene un formato inválido.")
    return value


def _fernet(version: str | None = None) -> Fernet:
    version = version or _key_version()
    env_name = "ARCA_CREDENTIALS_MASTER_KEY" if version == "v1" else f"ARCA_CREDENTIALS_MASTER_KEY_{version.upper()}"
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        raise FiscalConfigurationError(f"Falta configurar la clave de cifrado {env_name} en el entorno seguro.")
    try:
        return Fernet(raw.encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise FiscalConfigurationError(f"La clave de cifrado {env_name} no es una clave Fernet válida.") from exc


def encrypt_secret(value: str | bytes) -> tuple[bytes, str]:
    """Encrypt a secret and return (ciphertext, key_version)."""
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    if not raw:
        raise FiscalCredentialError("No se puede guardar una credencial vacía.")
    version = _key_version()
    return _fernet(version).encrypt(raw), version


def decrypt_secret(ciphertext: bytes, key_version: str) -> bytes:
    """Decrypt only with the explicitly recorded key version."""
    try:
        return _fernet(key_version).decrypt(bytes(ciphertext))
    except InvalidToken as exc:
        raise FiscalCredentialError("No se pudo descifrar la credencial fiscal; verificar la clave de cifrado configurada.") from exc
