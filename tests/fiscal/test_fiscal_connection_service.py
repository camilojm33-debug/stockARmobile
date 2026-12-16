from datetime import datetime, timedelta, timezone
import base64

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app import Company, FiscalAuthTicket, FiscalConnection, FiscalCredential, FiscalProductionAuthorization, db
from services.fiscal.certificates import inspect_certificate
from services.fiscal.connection_service import (
    configure_connection,
    confirm_delegation,
    expected_certificate_cuit,
    load_credentials,
    resolve_connection,
    select_connection,
    store_credentials,
)
from services.fiscal.exceptions import (
    FiscalConfigurationError,
    FiscalCredentialError,
    FiscalTenantError,
)


def _make_certificate(cuit):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "StockArMobile test"),
        x509.NameAttribute(NameOID.SERIAL_NUMBER, f"CUIT {cuit}"),
    ])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic test CA")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=10))
        .sign(issuer_key, hashes.SHA256())
    )
    return (
        certificate.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
    )


def _set_operator_secret_env(monkeypatch, cuit):
    certificate, private_key = _make_certificate(cuit)
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", cuit)
    monkeypatch.setenv(
        "ARCA_OPERATOR_CERTIFICATE_B64_HOMOLOGACION",
        base64.b64encode(certificate.encode("ascii")).decode("ascii"),
    )
    monkeypatch.setenv(
        "ARCA_OPERATOR_PRIVATE_KEY_B64_HOMOLOGACION",
        base64.b64encode(private_key.encode("ascii")).decode("ascii"),
    )
    return certificate, private_key


def _company(name, cuit):
    company = Company(name=name, tax_id=cuit, active=True)
    db.session.add(company)
    db.session.flush()
    return company


def test_production_environment_is_locked_by_default(app, monkeypatch):
    monkeypatch.delenv("ARCA_PRODUCTION_ENABLED", raising=False)
    company = _company("Comercio no productivo", "20-12345678-6")
    with pytest.raises(FiscalConfigurationError, match="bloqueada"):
        configure_connection(
            db.session, company=company, user_id=None, mode="own", environment="produccion"
        )


def test_existing_production_connection_cannot_be_used_when_flag_is_disabled(app, monkeypatch):
    monkeypatch.delenv("ARCA_PRODUCTION_ENABLED", raising=False)
    company = _company("Conexión productiva existente", "20-12345678-6")
    db.session.add(FiscalConnection(
        company_id=company.id, mode="own", environment="produccion",
        issuer_cuit="20123456786", status="ready",
    ))
    db.session.commit()

    with pytest.raises(FiscalConfigurationError, match="bloqueada"):
        resolve_connection(company_id=company.id, require_ready=True)


def test_preflight_lock_preserves_existing_profile_and_blocks_profile_switch(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Conexión en emisión", "20-12345678-6")
    own = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    own.issuance_lock_key = "in-flight"
    own.issuance_lock_acquired_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()

    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    operator_certificate, operator_key = _set_operator_secret_env(monkeypatch, "30-76543210-9")
    delegated = configure_connection(
        db.session, company=company, user_id=None, mode="delegated",
        environment="homologacion",
    )
    db.session.commit()

    assert delegated.id != own.id
    assert own.is_selected is True
    assert delegated.is_selected is False
    assert own.issuance_lock_key == "in-flight"
    confirm_delegation(db.session, company_id=company.id, connection_id=delegated.id)
    db.session.commit()

    with pytest.raises(FiscalConfigurationError, match="emisión fiscal en curso"):
        select_connection(db.session, company_id=company.id, connection_id=delegated.id)

    certificate, private_key = _make_certificate("20-12345678-6")
    with pytest.raises(FiscalConfigurationError, match="emisión"):
        store_credentials(
            db.session, company_id=company.id, connection_id=own.id,
            certificate_pem=certificate, private_key_pem=private_key,
        )
    assert operator_certificate and operator_key


def test_own_connection_uses_company_cuit_as_issuer(app):
    company = _company("Comercio propio", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    db.session.commit()

    assert connection.issuer_cuit == "20123456786"
    assert connection.operator_cuit is None
    assert expected_certificate_cuit(connection) == "20123456786"
    assert connection.status == "pending_credentials"


def test_delegated_connection_uses_operator_certificate_but_keeps_tenant_as_issuer(app, monkeypatch):
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    company = _company("Comercio delegado", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    db.session.commit()

    assert connection.issuer_cuit == "20123456786"
    assert connection.operator_cuit == "30765432109"
    assert expected_certificate_cuit(connection) == "30765432109"


def test_delegated_connection_fails_without_operator_cuit(app, monkeypatch):
    monkeypatch.delenv("ARCA_OPERATOR_CUIT", raising=False)
    company = _company("Comercio sin operador", "20-12345678-6")

    with pytest.raises(FiscalConfigurationError, match="ARCA_OPERATOR_CUIT"):
        configure_connection(
            db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
        )


def test_storing_credentials_encrypts_them_and_never_persists_plaintext(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")
    company = _company("Comercio con credencial", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    certificate, private_key = _make_certificate("20-12345678-6")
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
    first = _company("Primer comercio", "20-12345678-6")
    second = _company("Segundo comercio", "27-12345678-0")
    connection = configure_connection(
        db.session, company=first, user_id=None, mode="own", environment="homologacion"
    )
    certificate, private_key = _make_certificate("20-12345678-6")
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


def test_delegated_operator_key_is_loaded_from_platform_secrets_not_tenant_db(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    certificate, private_key = _set_operator_secret_env(monkeypatch, "30-76543210-9")
    company = _company("Comercio delegado central", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )

    confirm_delegation(db.session, company_id=company.id, connection_id=connection.id)
    db.session.commit()
    loaded = load_credentials(company_id=company.id, connection_id=connection.id)

    assert connection.issuer_cuit == "20123456786"
    assert connection.operator_cuit == "30765432109"
    assert loaded["certificate_pem"] == certificate.encode("ascii")
    assert loaded["private_key_pem"] == private_key.encode("ascii")
    assert FiscalCredential.query.filter_by(company_id=company.id, connection_id=connection.id).count() == 0

    same_connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    db.session.commit()
    assert same_connection.id == connection.id
    assert same_connection.status == "ready"
    assert same_connection.delegation_confirmed_at is not None


def test_tenant_cannot_upload_central_operator_private_key(app, monkeypatch):
    _set_operator_secret_env(monkeypatch, "30-76543210-9")
    company = _company("Comercio delegado", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    certificate, private_key = _make_certificate("30-76543210-9")
    with pytest.raises(FiscalConfigurationError, match="administran centralmente"):
        store_credentials(
            db.session,
            company_id=company.id,
            connection_id=connection.id,
            certificate_pem=certificate,
            private_key_pem=private_key,
        )


def test_delegated_production_never_falls_back_to_homologation_certificate(app, monkeypatch):
    _set_operator_secret_env(monkeypatch, "30-76543210-9")
    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.delenv("ARCA_OPERATOR_CERTIFICATE_B64_PRODUCCION", raising=False)
    monkeypatch.delenv("ARCA_OPERATOR_PRIVATE_KEY_B64_PRODUCCION", raising=False)
    company = _company("Comercio delegado producción", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="produccion"
    )
    with pytest.raises(FiscalCredentialError, match="ARCA_OPERATOR_CERTIFICATE_B64_PRODUCCION"):
        confirm_delegation(db.session, company_id=company.id, connection_id=connection.id)


def test_delegation_requires_platform_operator_certificate_secrets(app, monkeypatch):
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    monkeypatch.delenv("ARCA_OPERATOR_CERTIFICATE_B64_HOMOLOGACION", raising=False)
    monkeypatch.delenv("ARCA_OPERATOR_PRIVATE_KEY_B64_HOMOLOGACION", raising=False)
    company = _company("Comercio sin secreto central", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    with pytest.raises(FiscalCredentialError, match="ARCA_OPERATOR_CERTIFICATE_B64_HOMOLOGACION"):
        confirm_delegation(db.session, company_id=company.id, connection_id=connection.id)


def test_delegated_connection_rejects_certificate_with_tenant_cuit_instead_of_operator(app, monkeypatch):
    certificate, private_key = _make_certificate("20-12345678-6")
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    monkeypatch.setenv("ARCA_OPERATOR_CERTIFICATE_B64_HOMOLOGACION", base64.b64encode(certificate.encode("ascii")).decode("ascii"))
    monkeypatch.setenv("ARCA_OPERATOR_PRIVATE_KEY_B64_HOMOLOGACION", base64.b64encode(private_key.encode("ascii")).decode("ascii"))
    company = _company("Comercio con certificado equivocado", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    with pytest.raises(FiscalCredentialError, match="CUIT titular"):
        load_credentials(company_id=company.id, connection_id=connection.id)


def test_configuring_another_environment_creates_a_separate_profile_and_preserves_credentials(app, monkeypatch):
    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Comercio con perfiles separados", "20-12345678-6")
    homologation = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    certificate, private_key = _make_certificate("20-12345678-6")
    store_credentials(
        db.session,
        company_id=company.id,
        connection_id=homologation.id,
        certificate_pem=certificate,
        private_key_pem=private_key,
    )
    db.session.add(FiscalAuthTicket(
        company_id=company.id,
        connection_id=homologation.id,
        environment="homologacion",
        service_name="wsfe",
        encrypted_token=b"token",
        encrypted_sign=b"sign",
        key_version="v1",
        expires_at=datetime.utcnow() + timedelta(minutes=5),
    ))
    db.session.commit()

    production = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="produccion"
    )
    db.session.commit()

    assert production.id != homologation.id
    assert production.environment == "produccion"
    assert production.status == "pending_credentials"
    assert production.is_selected is False
    assert homologation.is_selected is True
    assert FiscalCredential.query.filter_by(company_id=company.id, connection_id=homologation.id).count() == 1
    assert FiscalAuthTicket.query.filter_by(company_id=company.id, connection_id=homologation.id).count() == 1


def test_per_company_production_authorization_requires_superadmin_and_is_audited(app, monkeypatch):
    from app import User
    from services.fiscal.connection_service import set_production_authorization

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    company = _company("Empresa autorización fiscal", "20-12345678-6")
    admin = User(username="fiscal_admin", email="fiscal-admin@example.test", role="admin", active=True)
    admin.set_password("test-password")
    superadmin = User(username="fiscal_superadmin", email="fiscal-superadmin@example.test", role="superadmin", active=True)
    superadmin.set_password("test-password")
    db.session.add_all([admin, superadmin])
    db.session.flush()

    with pytest.raises(FiscalTenantError, match="SuperAdmin"):
        set_production_authorization(
            db.session,
            company_id=company.id,
            authorized_by_user_id=admin.id,
            enabled=True,
            reason="Intento de auto habilitación",
        )

    with pytest.raises(FiscalConfigurationError, match="requisitos pendientes"):
        set_production_authorization(
            db.session,
            company_id=company.id,
            authorized_by_user_id=superadmin.id,
            enabled=True,
            reason="Intento sin perfil fiscal completo",
        )

    status = set_production_authorization(
        db.session,
        company_id=company.id,
        authorized_by_user_id=superadmin.id,
        enabled=False,
        reason="Suspensión administrativa preventiva",
    )
    db.session.commit()

    assert status["enabled"] is False
    assert FiscalProductionAuthorization.query.filter_by(company_id=company.id).count() == 1



def test_own_and_delegated_profiles_coexist_without_sharing_credentials_or_tickets(app, monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Comercio con ambos perfiles", "20-12345678-6")
    own = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    own_certificate, own_key = _make_certificate("20-12345678-6")
    own_credential = store_credentials(
        db.session,
        company_id=company.id,
        connection_id=own.id,
        certificate_pem=own_certificate,
        private_key_pem=own_key,
    )
    db.session.commit()

    operator_certificate, operator_key = _set_operator_secret_env(monkeypatch, "30-76543210-9")
    delegated = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    db.session.commit()
    assert own.is_selected is True
    assert delegated.is_selected is False
    assert own.id != delegated.id

    confirm_delegation(db.session, company_id=company.id, connection_id=delegated.id)
    expiry = datetime.utcnow() + timedelta(minutes=10)
    db.session.add_all([
        FiscalAuthTicket(
            company_id=company.id, connection_id=own.id, environment="homologacion",
            service_name="wsfe", encrypted_token=b"own-token", encrypted_sign=b"own-sign",
            key_version="v1", expires_at=expiry,
        ),
        FiscalAuthTicket(
            company_id=company.id, connection_id=delegated.id, environment="homologacion",
            service_name="wsfe", encrypted_token=b"delegated-token", encrypted_sign=b"delegated-sign",
            key_version="render-secret", expires_at=expiry,
        ),
    ])
    db.session.commit()

    own_loaded = load_credentials(company_id=company.id, connection_id=own.id)
    delegated_loaded = load_credentials(company_id=company.id, connection_id=delegated.id)
    assert own_loaded["certificate_pem"] == own_certificate.encode("ascii")
    assert own_loaded["private_key_pem"] == own_key.encode("ascii")
    assert delegated_loaded["certificate_pem"] == operator_certificate.encode("ascii")
    assert delegated_loaded["private_key_pem"] == operator_key.encode("ascii")
    assert FiscalCredential.query.filter_by(company_id=company.id, connection_id=own.id).count() == 1
    assert FiscalCredential.query.filter_by(company_id=company.id, connection_id=delegated.id).count() == 0
    assert own_credential.certificate_cuit == own.issuer_cuit
    assert own.issuer_cuit == delegated.issuer_cuit
    assert own.operator_cuit is None
    assert delegated.operator_cuit == "30765432109"

    selected = select_connection(db.session, company_id=company.id, connection_id=delegated.id)
    db.session.commit()
    assert selected.id == delegated.id
    assert delegated.is_selected is True
    assert own.is_selected is False
    assert own_loaded["fingerprint"] == own_credential.certificate_fingerprint

    selected_back = select_connection(db.session, company_id=company.id, connection_id=own.id)
    db.session.commit()
    assert selected_back.id == own.id
    assert own.is_selected is True
    assert delegated.is_selected is False
    assert load_credentials(company_id=company.id, connection_id=delegated.id)["certificate_pem"] == operator_certificate.encode("ascii")


def test_selecting_another_profile_is_blocked_while_an_unresolved_attempt_exists(app, monkeypatch):
    from app import FiscalDocument

    monkeypatch.setenv("ARCA_OPERATOR_CUIT", "30-76543210-9")
    certificate, private_key = _set_operator_secret_env(monkeypatch, "30-76543210-9")
    company = _company("Comercio con intento sin conciliar", "20-12345678-6")
    own = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    delegated = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="homologacion"
    )
    confirm_delegation(db.session, company_id=company.id, connection_id=delegated.id)
    db.session.add(FiscalDocument(
        company_id=company.id,
        connection_id=own.id,
        source_type="sale",
        source_id=321,
        idempotency_key="own-pending-123",
        issuer_cuit=own.issuer_cuit,
        environment="homologacion",
        cbte_tipo=11,
        pos_number=3,
        cbte_number=2,
        status="unknown",
        total_amount=100,
        request_fingerprint="b" * 64,
    ))
    db.session.commit()
    with pytest.raises(FiscalConfigurationError, match="pendiente o indeterminado"):
        select_connection(db.session, company_id=company.id, connection_id=delegated.id)
    assert own.is_selected is True
    assert delegated.is_selected is False
    assert certificate and private_key


def test_pos_readiness_requires_one_point_per_active_branch_and_checks_exports(app):
    from app import Branch, FiscalExportPointOfSale, FiscalPointOfSale
    from services.fiscal.connection_service import get_point_of_sale_readiness

    company = _company("Empresa con sucursales fiscales", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    first = Branch(company_id=company.id, name="Centro", code="CENTRO", active=True)
    second = Branch(company_id=company.id, name="Norte", code="NORTE", active=True)
    inactive = Branch(company_id=company.id, name="Cerrada", code="CERRADA", active=False)
    db.session.add_all([first, second, inactive])
    db.session.flush()

    db.session.add(FiscalPointOfSale(
        company_id=company.id, connection_id=connection.id,
        branch_id=first.id, pos_number=11, active=True,
    ))
    db.session.add(FiscalExportPointOfSale(
        company_id=company.id, connection_id=connection.id,
        branch_id=first.id, pos_number=91, active=True,
    ))
    # Legacy data can retain an active POS linked to an inactive branch.
    # It must be surfaced for repair and must not satisfy an active branch.
    db.session.add(FiscalPointOfSale(
        company_id=company.id, connection_id=connection.id,
        branch_id=inactive.id, pos_number=13, active=True,
    ))
    db.session.flush()

    domestic = get_point_of_sale_readiness(company_id=company.id, connection_id=connection.id)
    export = get_point_of_sale_readiness(company_id=company.id, connection_id=connection.id, export=True)
    assert domestic["ready"] is False
    assert domestic["missing_branch_ids"] == [second.id]
    assert domestic["inactive_branch_assignments"] == [{
        "branch_id": inactive.id,
        "branch_name": "Cerrada",
        "point_numbers": [13],
    }]
    assert export["ready"] is False
    assert export["missing_branch_ids"] == [second.id]

    db.session.add(FiscalPointOfSale(
        company_id=company.id, connection_id=connection.id,
        branch_id=second.id, pos_number=12, active=True,
    ))
    db.session.add(FiscalExportPointOfSale(
        company_id=company.id, connection_id=connection.id,
        branch_id=second.id, pos_number=92, active=True,
    ))
    db.session.flush()

    domestic = get_point_of_sale_readiness(company_id=company.id, connection_id=connection.id)
    export = get_point_of_sale_readiness(company_id=company.id, connection_id=connection.id, export=True)
    assert domestic["ready"] is True
    assert export["ready"] is True
    assert domestic["branch_count"] == 2
    assert export["branch_count"] == 2


def test_production_preflight_does_not_accept_homologation_profile(app, monkeypatch):
    from services.fiscal.connection_service import get_production_authorization_status

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Empresa solo homologación", "20-12345678-6")
    profile = configure_connection(db.session, company=company, user_id=None, mode="own", environment="homologacion")
    cert, key = _make_certificate("20-12345678-6")
    store_credentials(db.session, company_id=company.id, connection_id=profile.id, certificate_pem=cert, private_key_pem=key)
    db.session.commit()

    status = get_production_authorization_status(company_id=company.id)
    assert status["environment"] is None
    assert status["requirements"]["production_profile_selected"] is False
    assert status["requirements"]["connection_ready"] is False
    assert status["requirements"]["certificate_valid"] is False
    assert status["requirements"]["production_point_of_sale"] is False


def test_production_preflight_requires_ready_production_profile_and_wsaa_ticket(app, monkeypatch):
    from app import FiscalPointOfSale, User
    from services.fiscal.connection_service import get_production_authorization_status, set_production_authorization

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = _company("Empresa producción sin ticket", "20-12345678-6")
    profile = configure_connection(db.session, company=company, user_id=None, mode="own", environment="produccion")
    cert, key = _make_certificate("20-12345678-6")
    store_credentials(db.session, company_id=company.id, connection_id=profile.id, certificate_pem=cert, private_key_pem=key)
    db.session.add(FiscalPointOfSale(company_id=company.id, connection_id=profile.id, pos_number=1, active=True))
    db.session.commit()

    status = get_production_authorization_status(company_id=company.id)
    assert status["requirements"]["production_profile_selected"] is True
    assert status["requirements"]["connection_ready"] is True
    assert status["requirements"]["certificate_valid"] is True
    assert status["requirements"]["production_point_of_sale"] is True
    assert status["requirements"]["wsaa_ticket_valid"] is False

    admin = User(username="prod_preflight_admin", email="prod-preflight@example.test", role="superadmin", active=True)
    admin.set_password("test-password")
    db.session.add(admin)
    db.session.flush()
    with pytest.raises(FiscalConfigurationError, match="requisitos pendientes"):
        set_production_authorization(
            db.session, company_id=company.id, authorized_by_user_id=admin.id,
            enabled=True, reason="Preflight sin ticket WSAA",
        )


def test_production_authorization_can_be_completed_through_read_only_preflight(app, monkeypatch):
    from app import FiscalAuthTicket, FiscalPointOfSale, User
    from services.fiscal.connection_service import (
        get_production_authorization_status, get_or_refresh_ticket,
        select_connection, set_production_authorization,
    )

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")

    company = _company("Empresa preflight productivo", "20-12345678-6")
    homologation = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="homologacion"
    )
    production = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="produccion"
    )
    certificate, private_key = _make_certificate("20-12345678-6")
    store_credentials(
        db.session, company_id=company.id, connection_id=production.id,
        certificate_pem=certificate, private_key_pem=private_key,
    )
    assert homologation.is_selected is True
    assert production.is_selected is False
    assert company.fiscal_production_enabled is False

    with pytest.raises(FiscalCredentialError, match="no está habilitada"):
        load_credentials(company_id=company.id, connection_id=production.id)

    credentials = load_credentials(
        company_id=company.id, connection_id=production.id,
        allow_pre_authorization_probe=True,
    )

    class FakeWSAA:
        def login(self, **kwargs):
            assert kwargs["environment"] == "produccion"
            return {
                "token": "synthetic-production-token",
                "sign": "synthetic-production-sign",
                "expires_at": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8),
            }

    with pytest.raises(FiscalConfigurationError, match="no está habilitada"):
        get_or_refresh_ticket(
            db.session, company_id=company.id, connection=production,
            credentials=credentials, wsaa_client=FakeWSAA(),
        )

    ticket = get_or_refresh_ticket(
        db.session, company_id=company.id, connection=production,
        credentials=credentials, wsaa_client=FakeWSAA(),
        allow_pre_authorization_probe=True,
    )
    assert ticket["token"] == "synthetic-production-token"

    # A live WSAA ticket alone is insufficient: selection must wait for the
    # successful WSFEv1 test marker bound to the current certificate.
    with pytest.raises(FiscalConfigurationError, match="prueba WSAA/WSFEv1"):
        select_connection(db.session, company_id=company.id, connection_id=production.id)

    # Simulate a successful read-only WSFEv1 response after WSAA authentication. read-only WSFEv1 response after WSAA authentication.
    production.last_successful_test_at = datetime.now(timezone.utc).replace(tzinfo=None)
    production.last_successful_test_fingerprint = credentials["fingerprint"]
    db.session.add(FiscalPointOfSale(
        company_id=company.id, connection_id=production.id, pos_number=7, active=True,
    ))
    db.session.flush()

    with pytest.raises(FiscalConfigurationError, match="requisitos pendientes"):
        user = User(username="preflight_superadmin", email="preflight-superadmin@example.test", role="superadmin", active=True)
        user.set_password("test-password")
        db.session.add(user)
        db.session.flush()
        set_production_authorization(
            db.session, company_id=company.id, authorized_by_user_id=user.id,
            enabled=True, reason="No seleccionar el perfil todavía",
        )

    selected = select_connection(
        db.session, company_id=company.id, connection_id=production.id
    )
    assert selected.is_selected is True
    ticket_row = FiscalAuthTicket.query.filter_by(
        company_id=company.id, connection_id=production.id,
        environment="produccion", service_name="wsfe",
    ).first()
    assert ticket_row is not None
    ticket_row.certificate_fingerprint = "old-certificate-fingerprint"
    db.session.flush()
    stale_status = get_production_authorization_status(company_id=company.id)
    assert stale_status["requirements"]["wsaa_ticket_valid"] is False
    ticket_row.certificate_fingerprint = credentials["fingerprint"]
    db.session.flush()
    status = get_production_authorization_status(company_id=company.id)
    assert status["requirements"]["production_profile_selected"] is True
    assert status["requirements"]["certificate_valid"] is True
    assert status["requirements"]["production_point_of_sale"] is True
    assert status["requirements"]["wsaa_ticket_valid"] is True
    assert status["requirements"]["wsfev1_test_passed"] is True

    user = User.query.filter_by(username="preflight_superadmin").first()
    enabled = set_production_authorization(
        db.session, company_id=company.id, authorized_by_user_id=user.id,
        enabled=True, reason="Preflight virtual completo aprobado",
    )
    assert enabled["enabled"] is True
    resolve_connection(company_id=company.id, require_ready=True)

    revoked = set_production_authorization(
        db.session, company_id=company.id, authorized_by_user_id=user.id,
        enabled=False, reason="Prueba virtual de revocación",
    )
    assert revoked["enabled"] is False
    with pytest.raises(FiscalConfigurationError, match="no está habilitada"):
        resolve_connection(company_id=company.id, require_ready=True)

    db.session.commit()
    assert FiscalAuthTicket.query.filter_by(
        company_id=company.id, connection_id=production.id, environment="produccion"
    ).count() == 1
    assert FiscalProductionAuthorization.query.filter_by(company_id=company.id).count() == 2


def test_production_test_evidence_is_invalidated_when_own_certificate_rotates(app, monkeypatch):
    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")
    company = _company("Empresa rotación certificado", "20-12345678-6")
    profile = configure_connection(
        db.session, company=company, user_id=None, mode="own", environment="produccion"
    )
    cert1, key1 = _make_certificate("20-12345678-6")
    credential = store_credentials(
        db.session, company_id=company.id, connection_id=profile.id,
        certificate_pem=cert1, private_key_pem=key1,
    )
    profile.last_successful_test_at = datetime.now(timezone.utc).replace(tzinfo=None)
    profile.last_successful_test_fingerprint = credential.certificate_fingerprint
    cert2, key2 = _make_certificate("20-12345678-6")
    store_credentials(
        db.session, company_id=company.id, connection_id=profile.id,
        certificate_pem=cert2, private_key_pem=key2,
    )
    assert profile.last_successful_test_at is None
    assert profile.last_successful_test_fingerprint is None


def test_delegated_wsaa_ticket_is_refreshed_when_operator_certificate_rotates(app, monkeypatch):
    import base64
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")
    operator_cuit = "30-76543210-9"

    cert_a, key_a = _make_certificate(operator_cuit)
    monkeypatch.setenv("ARCA_OPERATOR_CUIT", operator_cuit)
    monkeypatch.setenv("ARCA_OPERATOR_CERTIFICATE_B64_PRODUCCION", base64.b64encode(cert_a.encode("ascii")).decode("ascii"))
    monkeypatch.setenv("ARCA_OPERATOR_PRIVATE_KEY_B64_PRODUCCION", base64.b64encode(key_a.encode("ascii")).decode("ascii"))

    company = _company("Empresa delegada con rotación", "20-12345678-6")
    connection = configure_connection(
        db.session, company=company, user_id=None, mode="delegated", environment="produccion"
    )
    confirm_delegation(db.session, company_id=company.id, connection_id=connection.id)
    first_credentials = load_credentials(
        company_id=company.id, connection_id=connection.id,
        allow_pre_authorization_probe=True,
    )

    class CountingWSAA:
        def __init__(self):
            self.calls = 0

        def login(self, **kwargs):
            self.calls += 1
            return {
                "token": f"operator-token-{self.calls}",
                "sign": f"operator-sign-{self.calls}",
                "expires_at": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8),
            }

    wsaa = CountingWSAA()
    first_ticket = get_or_refresh_ticket(
        db.session, company_id=company.id, connection=connection,
        credentials=first_credentials, wsaa_client=wsaa,
        allow_pre_authorization_probe=True,
    )
    assert first_ticket["token"] == "operator-token-1"

    cert_b, key_b = _make_certificate(operator_cuit)
    monkeypatch.setenv("ARCA_OPERATOR_CERTIFICATE_B64_PRODUCCION", base64.b64encode(cert_b.encode("ascii")).decode("ascii"))
    monkeypatch.setenv("ARCA_OPERATOR_PRIVATE_KEY_B64_PRODUCCION", base64.b64encode(key_b.encode("ascii")).decode("ascii"))
    second_credentials = load_credentials(
        company_id=company.id, connection_id=connection.id,
        allow_pre_authorization_probe=True,
    )
    assert second_credentials["fingerprint"] != first_credentials["fingerprint"]

    second_ticket = get_or_refresh_ticket(
        db.session, company_id=company.id, connection=connection,
        credentials=second_credentials, wsaa_client=wsaa,
        allow_pre_authorization_probe=True,
    )
    assert second_ticket["token"] == "operator-token-2"
    assert wsaa.calls == 2
