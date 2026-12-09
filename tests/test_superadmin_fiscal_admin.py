def _login_superadmin(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def test_superadmin_fiscal_console_rejects_tenant_admin_and_lists_companies(app):
    from app import Company, User, db

    with app.app_context():
        company = Company(name="Empresa Fiscal QA", tax_id="20123456786", active=True)
        superadmin = User(username="fiscal_superadmin", email="fiscal-superadmin@test.local", role="superadmin", active=True)
        superadmin.set_password("test-password")
        tenant_admin = User(username="fiscal_tenant_admin", email="fiscal-tenant@test.local", role="admin", active=True)
        tenant_admin.set_password("tenant-password")
        db.session.add_all([company, superadmin, tenant_admin])
        db.session.flush()
        tenant_admin.company_id = company.id
        db.session.commit()
        superadmin_id, tenant_id = superadmin.id, tenant_admin.id

    client = app.test_client()
    _login_superadmin(client, superadmin_id)
    response = client.get("/superadmin/fiscal/empresas")
    assert response.status_code == 200
    assert b"Empresa Fiscal QA" in response.data

    with client.session_transaction() as session:
        session["_user_id"] = str(tenant_id)
        session["_fresh"] = True
    assert client.get("/superadmin/fiscal/empresas").status_code == 403


def test_superadmin_fiscal_editor_updates_shared_company_billing_data_and_audit(app):
    import json
    from app import AuditLog, Company, User, db
    from services.business_billing_service import BusinessBillingService

    with app.app_context():
        company = Company(name="Nombre anterior", tax_id="20123456786", legal_name="Razón anterior", active=True)
        admin = User(username="fiscal_editor", email="fiscal-editor@test.local", role="superadmin", active=True)
        admin.set_password("test-password")
        db.session.add_all([company, admin])
        db.session.commit()
        company_id, admin_id = company.id, admin.id

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_id}/datos",
        data={
            "step_up_password": "test-password",
            "reason": "Actualización según constancia vigente",
            "trade_name": "Comercio actualizado",
            "legal_name": "Comercio Actualizado SRL",
            "tax_id": "20-12345678-6",
            "iva_condition_id": "6",
            "activity_start": "2024-01-10",
            "fiscal_address": "Av. Siempre Viva 123",
            "province": "Chaco",
            "city": "Resistencia",
            "postal_code": "3500",
            "gross_income": "123-456789-0",
            "jurisdiction": "Chaco",
            "branch_name": "Casa central",
            "additional_data": "Datos tributarios adicionales verificados.",
            "doc_factura_b": "1",
        },
    )
    assert response.status_code == 302
    with app.app_context():
        company = db.session.get(Company, company_id)
        assert company.name == "Comercio actualizado"
        assert company.legal_name == "Comercio Actualizado SRL"
        assert company.tax_id == "20123456786"
        assert company.address == "Av. Siempre Viva 123"
        assert company.province == "Chaco"
        assert company.city == "Resistencia"
        fiscal = BusinessBillingService.load_config(company)["fiscal"]
        assert fiscal["iva_condition_id"] == 6
        assert fiscal["iva_condition"] == "Monotributo"
        assert fiscal["activity_start"] == "2024-01-10"
        assert fiscal["gross_income"] == "123-456789-0"
        assert fiscal["jurisdiction"] == "Chaco"
        assert fiscal["additional_data"] == "Datos tributarios adicionales verificados."
        assert BusinessBillingService.load_config(company)["documents_enabled"]["factura_b"] is True
        row = AuditLog.query.filter_by(action="superadmin_fiscal_profile_updated", company_id=company_id).first()
        assert row is not None
        changes = json.loads(row.detail)["changes"]
        assert changes["trade_name"]["new"] == "Comercio actualizado"
        assert changes["legal_name"]["new"] == "Comercio Actualizado SRL"


def test_superadmin_fiscal_editor_rejects_invalid_cuit_without_partial_updates(app):
    from app import Company, User, db

    with app.app_context():
        company = Company(name="Empresa intacta", tax_id="20123456786", legal_name="Razón intacta", active=True)
        admin = User(username="fiscal_invalid", email="fiscal-invalid@test.local", role="superadmin", active=True)
        admin.set_password("test-password")
        db.session.add_all([company, admin])
        db.session.commit()
        company_id, admin_id = company.id, admin.id

    client = app.test_client()
    _login_superadmin(client, admin_id)
    client.post(
        f"/superadmin/fiscal/empresas/{company_id}/datos",
        data={
            "step_up_password": "test-password",
            "reason": "Intento de CUIT incorrecto",
            "trade_name": "No debe guardarse",
            "legal_name": "Razón adulterada",
            "tax_id": "20111111111",
            "iva_condition_id": "6",
            "activity_start": "",
            "fiscal_address": "",
            "province": "",
            "city": "",
            "postal_code": "",
            "gross_income": "",
            "jurisdiction": "",
            "branch_name": "Casa central",
        },
    )
    with app.app_context():
        company = db.session.get(Company, company_id)
        assert company.name == "Empresa intacta"
        assert company.tax_id == "20123456786"
        assert company.legal_name == "Razón intacta"


def test_superadmin_fiscal_profile_actions_cannot_cross_company_boundaries(app):
    from app import Company, FiscalConnection, User, db

    with app.app_context():
        company_a = Company(name="Empresa A", tax_id="20123456786", active=True)
        company_b = Company(name="Empresa B", tax_id="30712345678", active=True)
        admin = User(username="fiscal_scope", email="fiscal-scope@test.local", role="superadmin", active=True)
        admin.set_password("test-password")
        db.session.add_all([company_a, company_b, admin])
        db.session.flush()
        connection = FiscalConnection(
            company_id=company_b.id, mode="own", environment="homologacion",
            issuer_cuit=company_b.tax_id, status="pending_credentials",
        )
        db.session.add(connection)
        db.session.commit()
        company_a_id, connection_id, admin_id = company_a.id, connection.id, admin.id

    client = app.test_client()
    _login_superadmin(client, admin_id)
    response = client.post(
        f"/superadmin/fiscal/empresas/{company_a_id}/perfiles/{connection_id}/probar",
        data={"step_up_password": "test-password"},
    )
    assert response.status_code == 404
