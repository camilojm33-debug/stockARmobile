from datetime import datetime, timedelta, timezone
import os

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app import Company, FiscalAuthTicket, FiscalConnection, FiscalCredential, db
from services.fiscal.certificates import inspect_certificate
from services.fiscal.connection_service import (
    configure_connection,
    confirm_delegation,
    expected_certificate_cuit,
    load_credentials,
    resolve_connection,
    store_credentials,
)
from services.fiscal.exceptions import (
    FiscalConfigurationError,
    FiscalCredentialError,
    FiscalTenantError,
)


def _make_certificate(cuit):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "StockArMobile test"),
        x509.NameAttribute(NameOID.SERIAL_NUMBER, f"CUIT {cuit}"),
    ])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=10))
        .sign(key, hashes.SHA256())
    )
    return (
        certificate.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
    )


def _company(name, cuit):
    company = Company(name=name, tax_id=cuit, active=True)
    db.session.add(company)
    db.session.flush()
    return company


def test_own_connection_uses_company_cuit_as_issuer(app):
    company = _company("Comercio propio", "20-12345678-9")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    db.session.commit()

    assert connection.issuer_cuit == "20123456789"
    assert connection.operator_cuit is None
    assert expected_certificate_cuit(connection) == "20123456789"
    assert connection.status == "pending_credentials"


def test_delegated_connection_uses_operator_certificate_but_keeps_tenant_as_issuer(app, monkeypatch):
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    company = _company("Comercio delegado", "20-12345678-9")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    db.session.commit()

    assert connection.issuer_cuit == "20123456789"
    assert connection.operator_cuit == "30765432109"
    assert expected_certificate_cuit(connection) == "30765432109"


def test_delegated_connection_fails_without_operator_cuit(app, monkeypatch):
    monkeypatch.delenv("ARCA_OPERATOR_CUIT", raising=False)
    company = _company("Comercio sin operador", "20-12345678-9")

    with pytest.raises(FiscalConfigurationError, match="ARCA_OPERATOR_CUIT"):
        configure_connection(
            db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
        )


def test_storing_credentials_encrypts_them_and_never_persists_plaintext(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")
    company = _company("Comercio con credencial", "20-12345678-9")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    certificate, private_key = _make_certificate("20-12345678-9")
    row = store_credentials(
        db.session,
        company_id=company.id,
        connection_id=connection.id,
        certificate_pem=certificate,
        private_key_pem=private_key,
    )
    db.session.commit()
    loaded = load_credentials(company_id=company.id, connection_id=connection.id)

    assert row.encrypted_certificate != certificate.encode("ascii")
    assert row.encrypted_private_key != private_key.encode("ascii")
    assert row.key_version == "v1"
    assert loaded["certificate_pem"] == certificate.encode("ascii")
    assert loaded["private_key_pem"] == private_key.encode("ascii")
    assert connection.status == "ready"


def test_credentials_for_different_tenant_are_rejected(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    first = _company("Primer comercio", "20-12345678-9")
    second = _company("Segundo comercio", "27-12345678-6")
    connection = configure_connection(
        db.session, company=first, user_id=None, mode="own", environment="homologacion"
    )
    certificate, private_key = _make_certificate("20-12345678-9")
    store_credentials(
        db.session,
        company_id=first.id,
        connection_id=connection.id,
        certificate_pem=certificate,
        private_key_pem=private_key,
    )
    db.session.commit()

    with pytest.raises(FiscalTenantError):
        load_credentials(company_id=second.id, connection_id=connection.id)


def test_reapplying_same_delegated_configuration_preserves_credential_and_delegation(app, monkeypatch):
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Comercio delegado persistente", "20-12345678-9")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    certificate, private_key = _make_certificate("30-76543210-9")
    credential = store_credentials(
        db.session,
        company_id=company.id,
        connection_id=connection.id,
        certificate_pem=certificate,
        private_key_pem=private_key,
    )
    confirm_delegation(db.session, company_id=company.id, connection_id=connection.id)
    db.session.commit()
    confirmed_at = connection.delegation_confirmed_at

    same_connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    db.session.commit()

    assert same_connection.id == connection.id
    assert same_connection.status == "ready"
    assert same_connection.delegation_confirmed_at == confirmed_at
    assert FiscalCredential.query.filter_by(company_id=company.id, connection_id=connection.id).count() == 1
    assert same_connection.issuer_cuit == "20123456789"
    assert credential.certificate_cuit == "30765432109"


def test_changing_environment_invalidates_old_certificate_and_ticket(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Comercio cambio ambiente", "20-12345678-9")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    certificate, private_key = _make_certificate("20-12345678-9")
    store_credentials(
        db.session,
        company_id=company.id,
        connection_id=connection.id,
        certificate_pem=certificate,
        private_key_pem=private_key,
    )
    db.session.add(FiscalAuthTicket(
        company_id=company.id,
        connection_id=connection.id,
        environment="homologacion",
        service_name="wsfe",
        encrypted_token=b"token",
        encrypted_sign=b"sign",
        key_version="v1",
        expires_at=datetime.utcnow() + timedelta(minutes=5),
    ))
    db.session.commit()

    updated = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="produccion"
    )
    db.session.commit()

    assert updated.environment == "produccion"
    assert updated.status == "pending_credentials"
    assert updated.delegation_confirmed_at is None
    assert FiscalCredential.query.filter_by(company_id=company.id, connection_id=connection.id).count() == 0
    assert FiscalAuthTicket.query.filter_by(company_id=company.id, connection_id=connection.id).count() == 0
