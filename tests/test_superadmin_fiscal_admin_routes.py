import json
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest


def _login_superadmin(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _records(app, *, mode="own", status="ready", name="Empresa Fiscal Routes"):
    from app import Company, FiscalConnection, User, db

    company = Company(name=name, tax_id="20123456786", legal_name="Empresa QA SRL", active=True)
    admin = User(
        username=f"fiscal_routes_{name.lower().replace(' ', '_')}",
        email=f"{name.lower().replace(' ', '.')}@test.local",
        role="superadmin",
        active=True,
    )
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id,
        mode=mode,
        environment="homologacion",
        issuer_cuit=company.tax_id,
        operator_cuit="30712345678" if mode == "delegated" else None,
        status=status,
        is_selected=False,
    )
    db.session.add(connection)
    db.session.commit()
    return company.id, admin.id, connection.id


def _detail_for_action(app, action, company_id):
    from app import AuditLog
    row = AuditLog.query.filter_by(action=action, company_id=company_id).order_by(AuditLog.id.desc()).first()
    assert row is not None
    return json.loads(row.detail)


def test_superadmin_fiscal_company_search_filters_by_name_and_tax_id(app):
    from app import Company, User, db

    db.session.add_all([
        Company(name="Empresa El Progreso", tax_id="20123456786", active=True),
        Company(name="Maderas QA", tax_id="30712345678", active=True),
    ])
    admin = User(username="fiscal_search_admin", email="fiscal-search@test.local", role="superadmin", active=True)
    admin.set_password("test-password")
    db.session.add(admin)
    db.session.commit()

    client = app.test_client()
    _login_superadmin(client, admin.id)
    by_name = client.get("/superadmin/fiscal/empresas?q=Progreso")
    assert by_name.status_code == 200
    assert b"Empresa El Progreso" in by_name.data
    assert b"Maderas QA" not in by_name.data

    by_cuit = client.get("/superadmin/fiscal/empresas?q=30712345678")
    assert by_cuit.status_code == 200
    assert b"Maderas QA" in by_cuit.data
    assert b"Empresa El Progreso" not in by_cuit.data


def test_superadmin_fiscal_mutation_requires_step_up_password(app):
    from app import Company, User, db

    company = Company(name="No modificar", tax_id="20123456786", active=True)
    admin = User(username="fiscal_no_stepup", email="fiscal-no-stepup@test.local", role="superadmin", active=True)
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.commit()

    client = app.test_client()
    _login_superadmin(client, admin.id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company.id}/datos",
        data={
            "trade_name": "Empresa DEMO - conservar",
            "legal_name": "Razón DEMO",
            "tax_id": "",
            "iva_condition_id": "",
            "activity_start": "",
            "fiscal_address": "",
            "province": "",
            "city": "",
            "postal_code": "",
            "gross_income": "",
            "jurisdiction": "",
            "branch_name": "Casa central",
            "additional_data": "Configuración de prueba que no debe perderse.",
            "doc_presupuesto": "1",
            "reason": "Configuración inicial DEMO",
        },
    )
    assert response.status_code == 200
    assert b'value="Empresa DEMO - conservar"' in response.data
    assert 'value="Razón DEMO"'.encode("utf-8") in response.data
    assert 'Configuración de prueba que no debe perderse.'.encode("utf-8") in response.data
    assert 'value="Configuración inicial DEMO"'.encode("utf-8") in response.data
    assert b'name="doc_presupuesto" value="1" checked' in response.data
    assert b'name="step_up_password"' in response.data
    db.session.refresh(company)
    assert company.name == "No modificar"


def test_superadmin_step_up_is_locked_after_five_recent_password_failures(app):
    from app import AuditLog, Company, User, db

    company = Company(name="Empresa sin cambios", tax_id="20123456786", active=True)
    admin = User(username="fiscal_locked_admin", email="fiscal-locked@test.local", role="superadmin", active=True)
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.flush()
    now = datetime.utcnow()
    db.session.add_all([
        AuditLog(
            user_id=admin.id,
            action="superadmin_step_up_failed",
            entity="superadmin_session",
            detail="Reautenticación fallida para acción administrativa sensible.",
            ip_address="192.0.2.10",
            created_at=now - timedelta(minutes=1),
        )
        for _ in range(5)
    ])
    db.session.commit()

    client = app.test_client()
    _login_superadmin(client, admin.id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company.id}/datos",
        data={
            "step_up_password": "test-password",
            "reason": "Intento de prueba",
            "trade_name": "No debe cambiar",
        },
    )
    assert response.status_code == 200
    assert b'value="Intento de prueba"' in response.data
    assert b'value="test-password"' not in response.data
    db.session.refresh(company)
    assert company.name == "Empresa sin cambios"


def test_superadmin_credential_upload_audits_public_certificate_metadata_only(app, monkeypatch):
    from app import AuditLog, db
    from services.fiscal import connection_service

    company_id, admin_id, connection_id = _records(app, status="pending_credentials")
    not_before = datetime(2026, 1, 1)
    not_after = datetime(2028, 1, 1)

    def fake_store_credentials(db_session, **kwargs):
        assert kwargs["company_id"] == company_id
        assert kwargs["connection_id"] == connection_id
        assert kwargs["certificate_pem"] == "CERTIFICATE TEST"
        assert kwargs["private_key_pem"] == "PRIVATE KEY MUST NOT BE AUDITED"
        return SimpleNamespace(
            certificate_fingerprint="AA:BB:CC:DD",
            certificate_subject="CN=Empresa QA",
            certificate_cuit="20123456786",
            certificate_serial="123456789",
            certificate_not_before=not_before,
            certificate_not_after=not_after,
        )

    monkeypatch.setattr(connection_service, "store_credentials", fake_store_credentials)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/credenciales",
        data={
            "step_up_password": "test-password",
            "certificate_file": (BytesIO(b"CERTIFICATE TEST"), "certificate.pem"),
            "private_key_file": (BytesIO(b"PRIVATE KEY MUST NOT BE AUDITED"), "private.pem"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 302

    row = AuditLog.query.filter_by(
        action="superadmin_fiscal_credentials_updated",
        company_id=company_id,
    ).first()
    assert row is not None
    detail = json.loads(row.detail)
    metadata = detail["certificate_metadata"]
    assert metadata["fingerprint"] == "AA:BB:CC:DD"
    assert metadata["certificate_cuit"] == "20123456786"
    assert metadata["serial"] == "123456789"
    assert metadata["not_before"] == not_before.isoformat()
    assert metadata["not_after"] == not_after.isoformat()
    assert "PRIVATE KEY MUST NOT BE AUDITED" not in row.detail
    assert "CERTIFICATE TEST" not in row.detail


def test_superadmin_delegation_route_audits_it_as_administrative_declaration(app, monkeypatch):
    from app import AuditLog, FiscalConnection, db
    from services.fiscal import connection_service

    company_id, admin_id, connection_id = _records(app, mode="delegated", status="pending_delegation")

    def fake_confirm(db_session, *, company_id, connection_id):
        connection = FiscalConnection.query.filter_by(
            id=connection_id, company_id=company_id
        ).first()
        connection.status = "ready"
        connection.delegation_confirmed_at = datetime.utcnow()
        return connection

    monkeypatch.setattr(connection_service, "confirm_delegation", fake_confirm)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/delegacion",
        data={"step_up_password": "test-password", "formal_delegation_done": "1"},
    )
    assert response.status_code == 302

    detail = _detail_for_action(app, "superadmin_fiscal_delegation_recorded", company_id)
    assert "Declaración administrativa" in detail["note"]
    connection = db.session.get(FiscalConnection, connection_id)
    assert connection.delegation_confirmed_at is not None


def _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id):
    from app import Company, FiscalConnection, db
    from services.fiscal import connection_service

    company = db.session.get(Company, company_id)
    connection = db.session.get(FiscalConnection, connection_id)
    monkeypatch.setattr(
        connection_service, "resolve_connection",
        lambda **kwargs: (company, connection),
    )
    monkeypatch.setattr(
        connection_service, "load_credentials",
        lambda **kwargs: {"certificate_pem": b"cert", "private_key_pem": b"key", "fingerprint": "f" * 64},
    )
    monkeypatch.setattr(
        connection_service, "get_or_refresh_ticket",
        lambda *args, **kwargs: {"token": "test-token", "sign": "test-sign"},
    )


def test_superadmin_test_connection_audits_success_and_sanitizes_remote_error(app, monkeypatch):
    from app import AuditLog
    from services.fiscal import wsfev1_client
    from services.fiscal.exceptions import FiscalAuthorizationError

    company_id, admin_id, connection_id = _records(app)
    _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id)

    class GoodWSFE:
        def __init__(self, environment):
            self.environment = environment

        def available_invoice_types(self, auth):
            return {"types": []}

        def available_points(self, auth):
            return {"points": []}

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", GoodWSFE)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    success = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/probar",
        data={"step_up_password": "test-password"},
    )
    assert success.status_code == 302
    success_detail = _detail_for_action(app, "superadmin_fiscal_connection_test", company_id)
    assert success_detail["result"] == "success"

    class FailingWSFE(GoodWSFE):
        def available_invoice_types(self, auth):
            raise FiscalAuthorizationError("PRIVATE SOAP RESPONSE MUST NOT BE AUDITED")

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", FailingWSFE)
    failure = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/probar",
        data={"step_up_password": "test-password"},
    )
    assert failure.status_code == 302
    failed_row = AuditLog.query.filter_by(
        action="superadmin_fiscal_connection_test",
        company_id=company_id,
    ).order_by(AuditLog.id.desc()).first()
    failed_detail = json.loads(failed_row.detail)
    assert failed_detail["result"] == "failed"
    assert failed_detail["error_type"] == "FiscalAuthorizationError"
    assert "PRIVATE SOAP RESPONSE MUST NOT BE AUDITED" not in failed_row.detail


def test_superadmin_select_connection_route_records_audit(app, monkeypatch):
    from app import FiscalConnection
    from services.fiscal import connection_service

    company_id, admin_id, connection_id = _records(app, status="ready")
    connection = FiscalConnection.query.get(connection_id)
    monkeypatch.setattr(
        connection_service, "select_connection",
        lambda db_session, **kwargs: connection,
    )

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/seleccionar",
        data={"step_up_password": "test-password"},
    )
    assert response.status_code == 302
    detail = _detail_for_action(app, "superadmin_fiscal_connection_selected", company_id)
    assert detail["connection_id"] == connection_id


def test_superadmin_sync_points_deactivates_missing_locals_and_audits_states(app, monkeypatch):
    from app import FiscalPointOfSale, db
    from services.fiscal import wsfev1_client

    company_id, admin_id, connection_id = _records(app, status="ready")
    old_point = FiscalPointOfSale(
        company_id=company_id, connection_id=connection_id, pos_number=1, active=True
    )
    db.session.add(old_point)
    db.session.commit()
    _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id)

    class FakeWSFE:
        def __init__(self, environment):
            self.environment = environment

        def available_points(self, auth):
            return {"ResultGet": {"PtoVenta": [
                {"Nro": 2, "Bloqueado": "S", "FchBaja": "00000000"},
                {"Nro": 3, "Bloqueado": "N", "FchBaja": "20250101"},
            ]}}

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", FakeWSFE)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/puntos/sincronizar",
        data={"step_up_password": "test-password"},
    )
    assert response.status_code == 302

    points = {
        point.pos_number: point
        for point in FiscalPointOfSale.query.filter_by(
            company_id=company_id, connection_id=connection_id
        ).all()
    }
    assert points[1].active is False  # Omitted from a non-empty authoritative ARCA result: retained but disabled.
    assert points[2].active is False  # ARCA explicitly returned a blocked point.
    assert points[3].active is False  # ARCA explicitly returned a point with a baja date.
    detail = _detail_for_action(app, "superadmin_fiscal_points_synchronized", company_id)
    assert detail["not_returned_deactivated"] == [1]
    assert detail["remotely_inactive"] == [2, 3]


def test_superadmin_sync_points_audits_homologation_code_602_without_changing_locals(app, monkeypatch):
    from app import FiscalPointOfSale
    from services.fiscal import wsfev1_client
    from services.fiscal.exceptions import FiscalAuthorizationError

    company_id, admin_id, connection_id = _records(app, status="ready")
    point = FiscalPointOfSale(
        company_id=company_id, connection_id=connection_id, pos_number=7, active=True
    )
    from app import db
    db.session.add(point)
    db.session.commit()
    _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id)

    class EmptyPointsWSFE:
        def __init__(self, environment):
            self.environment = environment

        def available_points(self, auth):
            raise FiscalAuthorizationError("WSFE 602")

        @staticmethod
        def is_empty_points_result_error(exc):
            return "602" in str(exc)

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", EmptyPointsWSFE)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/puntos/sincronizar",
        data={"step_up_password": "test-password"},
    )
    assert response.status_code == 302
    db.session.refresh(point)
    assert point.active is True
    detail = _detail_for_action(app, "superadmin_fiscal_points_synchronized", company_id)
    assert detail["result"] == "no_points"
    assert detail["arca_error_code"] == 602
    assert detail["local_points_changed"] is False


def test_superadmin_assign_point_branch_is_audited_and_company_scoped(app):
    from app import Branch, FiscalPointOfSale, db

    company_id, admin_id, connection_id = _records(app, status="ready")
    branch = Branch(company_id=company_id, name="Sucursal Centro", code="CENTRO")
    point = FiscalPointOfSale(
        company_id=company_id, connection_id=connection_id, pos_number=4, active=True
    )
    db.session.add_all([branch, point])
    db.session.commit()

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/puntos/{point.id}/sucursal",
        data={"step_up_password": "test-password", "branch_id": str(branch.id)},
    )
    assert response.status_code == 302
    db.session.refresh(point)
    assert point.branch_id == branch.id
    detail = _detail_for_action(app, "superadmin_fiscal_point_branch_updated", company_id)
    assert detail["branch_id"] == branch.id


def test_cuit_change_with_delegated_profile_rolls_back_when_operator_is_not_configured(app, monkeypatch):
    from app import Company, FiscalConnection, db

    monkeypatch.delenv("ARCA_OPERATOR_CUIT", raising=False)
    company = Company(
        name="Empresa original",
        tax_id="20123456786",
        legal_name="Razón original",
        active=True,
    )
    admin = __import__("app").User(
        username="fiscal_delegated_cuit",
        email="fiscal-delegated-cuit@test.local",
        role="superadmin",
        active=True,
    )
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.flush()
    profile = FiscalConnection(
        company_id=company.id,
        mode="delegated",
        environment="homologacion",
        issuer_cuit=company.tax_id,
        operator_cuit="30712345678",
        status="pending_delegation",
    )
    db.session.add(profile)
    db.session.commit()
    company_id, admin_id = company.id, admin.id

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/datos",
        data={
            "step_up_password": "test-password",
            "reason": "Cambio de identidad fiscal solicitado",
            "trade_name": "Nombre no debe persistir",
            "legal_name": "Razón no debe persistir",
            "tax_id": "30712345671",
            "iva_condition_id": "6",
            "activity_start": "",
            "fiscal_address": "Domicilio de prueba",
            "province": "Chaco",
            "city": "Resistencia",
            "postal_code": "3500",
            "gross_income": "",
            "jurisdiction": "Chaco",
            "branch_name": "Casa central",
            "additional_data": "",
        },
    )
    assert response.status_code == 200
    assert b'value="Nombre no debe persistir"' in response.data
    db.session.expire_all()
    company = db.session.get(Company, company_id)
    assert company.name == "Empresa original"
    assert company.tax_id == "20123456786"
    assert company.legal_name == "Razón original"


def test_superadmin_create_connection_homologation_records_audit(app, monkeypatch):
    from app import Company, FiscalConnection, User, db
    from services.fiscal import connection_service

    company = Company(name="Empresa sin perfil", tax_id="20123456786", active=True)
    admin = User(username="fiscal_create_profile", email="fiscal-create-profile@test.local", role="superadmin", active=True)
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.commit()
    company_id, admin_id = company.id, admin.id

    def fake_configure(db_session, *, company, user_id, mode, environment):
        profile = FiscalConnection(
            company_id=company.id,
            mode=mode,
            environment=environment,
            issuer_cuit=company.tax_id,
            status="pending_credentials",
            created_by_user_id=user_id,
        )
        db_session.add(profile)
        db_session.flush()
        return profile

    monkeypatch.setattr(connection_service, "configure_connection", fake_configure)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles",
        data={
            "step_up_password": "test-password",
            "mode": "own",
            "environment": "homologacion",
        },
    )
    assert response.status_code == 302
    profile = FiscalConnection.query.filter_by(company_id=company_id).first()
    assert profile is not None
    assert profile.environment == "homologacion"
    detail = _detail_for_action(app, "superadmin_fiscal_connection_created", company_id)
    assert detail["connection_id"] == profile.id
    assert detail["mode"] == "own"


def test_superadmin_create_connection_rejects_forged_production_request(app, monkeypatch):
    from app import Company, FiscalConnection, User, db

    monkeypatch.delenv("ARCA_PRODUCTION_ENABLED", raising=False)
    company = Company(name="Empresa producción bloqueada", tax_id="20123456786", active=True)
    admin = User(username="fiscal_production_block", email="fiscal-production-block@test.local", role="superadmin", active=True)
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.commit()
    company_id, admin_id = company.id, admin.id

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles",
        data={
            "step_up_password": "test-password",
            "mode": "own",
            "environment": "produccion",
        },
    )
    assert response.status_code == 302
    assert FiscalConnection.query.filter_by(
        company_id=company_id, environment="produccion"
    ).first() is None


def test_superadmin_sync_points_empty_successful_response_deactivates_local_pos(app, monkeypatch):
    from app import Branch, FiscalPointOfSale, db
    from services.fiscal import wsfev1_client

    company_id, admin_id, connection_id = _records(app, status="ready")
    branch = Branch(company_id=company_id, name="Sucursal Histórica", code="HIST")
    point = FiscalPointOfSale(
        company_id=company_id,
        connection_id=connection_id,
        pos_number=8,
        active=True,
        branch_id=None,
    )
    db.session.add_all([branch, point])
    db.session.flush()
    point.branch_id = branch.id
    db.session.commit()
    _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id)

    class EmptySuccessfulWSFE:
        def __init__(self, environment):
            self.environment = environment

        def available_points(self, auth):
            return {"ResultGet": {"PtoVenta": []}}

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", EmptySuccessfulWSFE)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/puntos/sincronizar",
        data={"step_up_password": "test-password"},
    )
    assert response.status_code == 302
    db.session.refresh(point)
    assert point.active is False
    assert point.branch_id == branch.id
    detail = _detail_for_action(app, "superadmin_fiscal_points_synchronized", company_id)
    assert detail["result"] == "success"
    assert detail["points_count"] == 0
    assert detail["not_returned_deactivated"] == [8]


def test_superadmin_fiscal_form_retains_values_after_incorrect_step_up_password(app):
    from app import Company, User, db

    company = Company(name="Empresa original", tax_id="20123456786", active=True)
    admin = User(
        username="fiscal_wrong_stepup",
        email="fiscal-wrong-stepup@test.local",
        role="superadmin",
        active=True,
    )
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.commit()
    company_id, admin_id = company.id, admin.id

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/datos",
        data={
            "step_up_password": "incorrect-password",
            "trade_name": "Nombre que tiene que conservarse",
            "legal_name": "Razón de prueba",
            "tax_id": "",
            "iva_condition_id": "",
            "activity_start": "",
            "fiscal_address": "",
            "province": "",
            "city": "",
            "postal_code": "",
            "gross_income": "",
            "jurisdiction": "",
            "branch_name": "Casa central",
            "additional_data": "Datos complementarios conservados.",
            "doc_presupuesto": "1",
            "reason": "Prueba de conservación del formulario",
        },
    )

    assert response.status_code == 200
    assert b'value="Nombre que tiene que conservarse"' in response.data
    assert 'value="Razón de prueba"'.encode("utf-8") in response.data
    assert 'Datos complementarios conservados.'.encode("utf-8") in response.data
    assert 'value="Prueba de conservación del formulario"'.encode("utf-8") in response.data
    assert b'incorrect-password' not in response.data
    with app.app_context():
        company = db.session.get(Company, company_id)
        assert company.name == "Empresa original"
        assert company.tax_id == "20123456786"


def test_production_connection_test_can_run_before_company_activation_and_records_evidence(app, monkeypatch):
    from app import Company, FiscalConnection, db
    from services.fiscal import wsfev1_client

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    company_id, admin_id, connection_id = _records(app, status="ready")
    company = db.session.get(Company, company_id)
    connection = db.session.get(FiscalConnection, connection_id)
    connection.environment = "produccion"
    company.fiscal_production_enabled = False
    db.session.commit()

    _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id)

    class ReadOnlyWSFE:
        def __init__(self, environment):
            assert environment == "produccion"

        def available_invoice_types(self, auth):
            assert auth["Token"] == "test-token"
            return {"ResultGet": {"DocTipo": []}}

        def available_points(self, auth):
            return {"ResultGet": {"PtoVenta": [{"Nro": 7, "Bloqueado": "N", "FchBaja": ""}]}}

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", ReadOnlyWSFE)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/probar",
        data={"step_up_password": "test-password"},
    )

    assert response.status_code == 302
    db.session.refresh(connection)
    assert connection.last_successful_test_at is not None
    assert connection.last_successful_test_fingerprint == "f" * 64
    assert company.fiscal_production_enabled is False
    detail = _detail_for_action(app, "superadmin_fiscal_connection_test", company_id)
    assert detail["result"] == "success"
    assert detail["certificate_fingerprint"] == "f" * 64


def test_production_points_can_be_synchronized_before_company_activation(app, monkeypatch):
    from app import Company, FiscalConnection, FiscalPointOfSale, db
    from services.fiscal import wsfev1_client

    monkeypatch.setenv("ARCA_PRODUCTION_ENABLED", "true")
    company_id, admin_id, connection_id = _records(app, status="ready")
    company = db.session.get(Company, company_id)
    connection = db.session.get(FiscalConnection, connection_id)
    connection.environment = "produccion"
    company.fiscal_production_enabled = False
    db.session.commit()

    _mock_fiscal_connection_calls(monkeypatch, company_id, connection_id)

    class ProductionWSFE:
        def __init__(self, environment):
            assert environment == "produccion"

        def available_points(self, auth):
            return {"ResultGet": {"PtoVenta": [
                {"Nro": 7, "Bloqueado": "N", "FchBaja": ""},
                {"Nro": 8, "Bloqueado": "S", "FchBaja": ""},
            ]}}

    monkeypatch.setattr(wsfev1_client, "WSFEv1Client", ProductionWSFE)
    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/perfiles/{connection_id}/puntos/sincronizar",
        data={"step_up_password": "test-password"},
    )

    assert response.status_code == 302
    points = {
        point.pos_number: point.active
        for point in FiscalPointOfSale.query.filter_by(
            company_id=company_id, connection_id=connection_id
        ).all()
    }
    assert points == {7: True, 8: False}
    assert company.fiscal_production_enabled is False
