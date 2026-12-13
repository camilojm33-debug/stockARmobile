from decimal import Decimal
from uuid import uuid4

import pytest
from werkzeug.datastructures import MultiDict

from services.fiscal.demo_mode import calculate_demo_document, is_demo_company


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _demo_company_and_admin():
    from app import Company, User, db

    company = Company(
        name="Empresa el progreso - DEMO",
        legal_name="EMPRESA EL PROGRESO - DEMO",
        tax_id=None,
        active=True,
    )
    admin = User(
        username=f"fiscal_demo_admin_{uuid4().hex[:8]}",
        email=f"fiscal-demo-{uuid4().hex[:8]}@test.local",
        role="admin",
        active=True,
    )
    admin.set_password("test-password")
    db.session.add_all([company, admin])
    db.session.flush()
    admin.company_id = company.id
    db.session.commit()
    return company, admin


def _demo_form(request_key=None, **overrides):
    values = [
        ("request_key", request_key or str(uuid4())),
        ("document_type", "factura_a"),
        ("concept", "productos"),
        ("receiver_name", "Cliente de prueba"),
        ("item_description", "Producto de demostración"),
        ("item_quantity", "2"),
        ("item_unit_price", "100.00"),
        ("item_vat_rate", "21"),
    ]
    values.extend(overrides.items())
    return MultiDict(values)


def test_demo_company_requires_demo_marker_empty_tax_identity_and_no_arca_profile(app):
    from app import Company, FiscalConnection, db

    with app.app_context():
        eligible = Company(
            name="Empresa el progreso - DEMO",
            legal_name="EMPRESA EL PROGRESO - DEMO",
            active=True,
        )
        no_marker = Company(
            name="Empresa real",
            legal_name="Empresa real",
            active=True,
        )
        with_tax_id = Company(
            name="Empresa con CUIT - DEMO",
            legal_name="EMPRESA CON CUIT - DEMO",
            tax_id="20123456786",
            active=True,
        )
        with_profile = Company(
            name="Empresa con perfil - DEMO",
            legal_name="EMPRESA CON PERFIL - DEMO",
            active=True,
        )
        db.session.add_all([eligible, no_marker, with_tax_id, with_profile])
        db.session.flush()
        db.session.add(FiscalConnection(
            company_id=with_profile.id,
            mode="own",
            environment="homologacion",
            issuer_cuit="20123456786",
            status="pending_credentials",
        ))
        db.session.commit()

        assert is_demo_company(eligible) is True
        assert is_demo_company(no_marker) is False
        assert is_demo_company(with_tax_id) is False
        assert is_demo_company(with_profile) is False


def test_demo_calculation_rounds_each_line_and_calculates_vat(app):
    result = calculate_demo_document(
        "factura_a",
        [
            {
                "description": "Producto",
                "quantity": "2",
                "unit_price": "100",
                "vat_rate": "21",
            },
            {
                "description": "Servicio",
                "quantity": "1.5",
                "unit_price": "200",
                "vat_rate": "10.5",
            },
        ],
    )
    assert result["net_amount"] == Decimal("500.00")
    assert result["vat_amount"] == Decimal("73.50")
    assert result["total_amount"] == Decimal("573.50")
    assert result["items"][0]["quantity"] == "2"
    assert result["items"][0]["vat_amount"] == "42.00"
    assert result["items"][1]["quantity"] == "1.5"
    assert result["items"][1]["vat_amount"] == "31.50"


def test_demo_factura_c_forces_iva_to_zero_and_rejects_invalid_quantities(app):
    result = calculate_demo_document(
        "factura_c",
        [{
            "description": "Servicio simplificado",
            "quantity": "1",
            "unit_price": "1000",
            "vat_rate": "21",
        }],
    )
    assert result["net_amount"] == Decimal("1000.00")
    assert result["vat_amount"] == Decimal("0.00")
    assert result["total_amount"] == Decimal("1000.00")
    assert result["items"][0]["vat_rate"] == "0"

    with pytest.raises(ValueError, match="cantidad"):
        calculate_demo_document(
            "factura_a",
            [{
                "description": "Producto",
                "quantity": "0",
                "unit_price": "100",
                "vat_rate": "21",
            }],
        )


def test_tenant_admin_can_create_demo_document_pdf_and_history_without_real_fiscal_records(app, monkeypatch):
    from app import (
        BusinessDocument,
        FiscalConnection,
        FiscalDemoDocument,
        FiscalDocument,
        Sale,
        db,
    )

    with app.app_context():
        company, admin = _demo_company_and_admin()
        company_id, admin_id = company.id, admin.id

    monkeypatch.setattr(
        "app.get_company_access_state",
        lambda company_id: {"status": "active", "can_access": True, "reason": ""},
    )
    client = app.test_client()
    _login(client, admin_id)

    center = client.get("/admin/facturacion/demo")
    assert center.status_code == 200
    assert b"Simulador fiscal DEMO" in center.data
    assert b"SIN VALIDEZ FISCAL" in center.data
    assert b"no se conecta a arca" in center.data.lower()

    request_key = str(uuid4())
    response = client.post(
        "/admin/facturacion/demo/crear",
        data=_demo_form(request_key),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Simulaci" in response.data
    with app.app_context():
        document = FiscalDemoDocument.query.filter_by(
            company_id=company_id,
            request_key=request_key,
        ).one()
        document_id = document.id
        assert document.status == "simulated"
        assert document.document_type == "factura_a"
        assert document.net_amount == Decimal("200.00")
        assert document.vat_amount == Decimal("42.00")
        assert document.total_amount == Decimal("242.00")
        assert FiscalConnection.query.filter_by(company_id=company_id).count() == 0
        assert FiscalDocument.query.filter_by(company_id=company_id).count() == 0
        assert BusinessDocument.query.filter_by(company_id=company_id).count() == 0
        assert Sale.query.filter_by(company_id=company_id).count() == 0

    pdf_response = client.get(f"/admin/facturacion/demo/{document_id}/pdf")
    assert pdf_response.status_code == 200
    assert pdf_response.mimetype == "application/pdf"
    assert pdf_response.data.startswith(b"%PDF")
    assert len(pdf_response.data) > 1000
    assert "demo" in pdf_response.headers.get("Content-Disposition", "").lower()

    repeated = client.post(
        "/admin/facturacion/demo/crear",
        data=_demo_form(request_key),
        follow_redirects=True,
    )
    assert repeated.status_code == 200
    with app.app_context():
        assert FiscalDemoDocument.query.filter_by(
            company_id=company_id, request_key=request_key
        ).count() == 1


def test_tenant_admin_can_use_isolated_simulator_for_real_company_with_arca_profile(app, monkeypatch):
    from app import (
        BusinessDocument,
        Company,
        FiscalConnection,
        FiscalDemoDocument,
        FiscalDocument,
        Sale,
        User,
        db,
    )

    with app.app_context():
        company = Company(
            name="Empresa real",
            legal_name="EMPRESA REAL SA",
            tax_id="20123456786",
            active=True,
        )
        admin = User(
            username="fiscal_demo_real_company",
            email="fiscal-demo-real@test.local",
            role="admin",
            active=True,
        )
        admin.set_password("test-password")
        db.session.add_all([company, admin])
        db.session.flush()
        admin.company_id = company.id
        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit="20123456786",
            status="pending_credentials",
        )
        db.session.add(connection)
        db.session.commit()
        company_id, admin_id = company.id, admin.id
        connection_id = connection.id

    monkeypatch.setattr(
        "app.get_company_access_state",
        lambda company_id: {"status": "active", "can_access": True, "reason": ""},
    )
    client = app.test_client()
    _login(client, admin_id)

    center = client.get("/admin/facturacion/demo")
    assert center.status_code == 200
    assert b"Simulador fiscal DEMO" in center.data
    assert b"SIN VALIDEZ FISCAL" in center.data

    request_key = str(uuid4())
    response = client.post(
        "/admin/facturacion/demo/crear",
        data=_demo_form(request_key),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Simulaci" in response.data

    with app.app_context():
        document = FiscalDemoDocument.query.filter_by(
            company_id=company_id,
            request_key=request_key,
        ).one()
        document_id = document.id
        assert document.status == "simulated"
        assert document.total_amount == Decimal("242.00")

        # Existing fiscal identity and ARCA connection are unchanged.
        connection = db.session.get(FiscalConnection, connection_id)
        assert connection is not None
        assert connection.issuer_cuit == "20123456786"
        assert connection.mode == "own"
        assert connection.environment == "homologacion"
        assert connection.status == "pending_credentials"
        assert FiscalConnection.query.filter_by(company_id=company_id).count() == 1

        # DEMO never creates real business/fiscal records.
        assert FiscalDocument.query.filter_by(company_id=company_id).count() == 0
        assert BusinessDocument.query.filter_by(company_id=company_id).count() == 0
        assert Sale.query.filter_by(company_id=company_id).count() == 0

    pdf_response = client.get(f"/admin/facturacion/demo/{document_id}/pdf")
    assert pdf_response.status_code == 200
    assert pdf_response.mimetype == "application/pdf"
    assert pdf_response.data.startswith(b"%PDF")

    with app.app_context():
        employee = User(
            username="fiscal_demo_employee",
            email="fiscal-demo-employee@test.local",
            role="user",
            active=True,
            company_id=company_id,
        )
        employee.set_password("test-password")
        db.session.add(employee)
        db.session.commit()
        employee_id = employee.id

    _login(client, employee_id)
    assert client.get("/admin/facturacion/demo").status_code == 403

def test_demo_pdf_download_is_company_scoped(app, monkeypatch):
    from app import FiscalDemoDocument, User, db

    with app.app_context():
        company_a, admin_a = _demo_company_and_admin()
        company_b = __import__("app").Company(
            name="Otra empresa - DEMO",
            legal_name="OTRA EMPRESA - DEMO",
            active=True,
        )
        admin_b = User(
            username="fiscal_demo_scope_other",
            email="fiscal-demo-scope@test.local",
            role="admin",
            active=True,
        )
        admin_b.set_password("test-password")
        db.session.add_all([company_b, admin_b])
        db.session.flush()
        admin_b.company_id = company_b.id
        document = FiscalDemoDocument(
            company_id=company_a.id,
            created_by_user_id=admin_a.id,
            request_key=str(uuid4()),
            issuer_name_snapshot=company_a.name,
            document_type="presupuesto",
            receiver_name="Cliente ficticio",
            concept="productos",
            items_json='[{"description":"Muestra","quantity":"1","unit_price":"10.00","vat_rate":"0","net_amount":"10.00","vat_amount":"0.00","total_amount":"10.00"}]',
            currency_code="ARS",
            net_amount=Decimal("10.00"),
            vat_amount=Decimal("0.00"),
            total_amount=Decimal("10.00"),
            status="simulated",
        )
        db.session.add(document)
        db.session.commit()
        doc_id, admin_b_id = document.id, admin_b.id

    monkeypatch.setattr(
        "app.get_company_access_state",
        lambda company_id: {"status": "active", "can_access": True, "reason": ""},
    )
    client = app.test_client()
    _login(client, admin_b_id)
    assert client.get(f"/admin/facturacion/demo/{doc_id}/pdf").status_code == 404



def _superadmin_account():
    from app import User, db

    superadmin = User(
        username=f"fiscal_demo_superadmin_{uuid4().hex[:8]}",
        email=f"fiscal-demo-superadmin-{uuid4().hex[:8]}@test.local",
        role="superadmin",
        active=True,
    )
    superadmin.set_password("test-password")
    db.session.add(superadmin)
    db.session.commit()
    return superadmin


def test_superadmin_can_simulate_for_any_active_company_without_impersonation(app):
    from app import (
        BusinessDocument,
        Company,
        FiscalConnection,
        FiscalDemoDocument,
        FiscalDocument,
        Sale,
        User,
        db,
    )

    with app.app_context():
        company = Company(
            name="Empresa el progreso",
            legal_name="EMPRESA EL PROGRESO SA",
            tax_id="20123456786",
            active=True,
        )
        second_company = Company(
            name="Empresa sin CUIT",
            legal_name="EMPRESA SIN CUIT",
            active=True,
        )
        inactive_company = Company(
            name="Empresa inactiva",
            legal_name="EMPRESA INACTIVA",
            active=False,
        )
        db.session.add_all([company, second_company, inactive_company])
        db.session.flush()
        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit="20123456786",
            status="pending_credentials",
        )
        db.session.add(connection)
        superadmin = _superadmin_account()
        company_id = company.id
        second_company_id = second_company.id
        inactive_company_id = inactive_company.id
        connection_id = connection.id
        superadmin_id = superadmin.id

    client = app.test_client()
    _login(client, superadmin_id)

    nav_response = client.get("/superadmin/fiscal/demo")
    assert nav_response.status_code == 200
    assert b"Simulador fiscal DEMO" in nav_response.data
    assert b"Empresa el progreso" in nav_response.data
    assert b"Empresa sin CUIT" in nav_response.data
    assert b"Empresa inactiva" not in nav_response.data
    assert b"Simulador disponible" in nav_response.data
    assert b"Abrir simulador" in nav_response.data

    # Super Admin gets an explicit company scope; no tenant session is switched.
    selected_response = client.get(f"/superadmin/fiscal/demo/{company_id}")
    assert selected_response.status_code == 200
    assert b"Simular una operaci" in selected_response.data
    with client.session_transaction() as session:
        assert session.get("_user_id") == str(superadmin_id)
        assert session.get("company_id") is None

    request_key = str(uuid4())
    response = client.post(
        f"/superadmin/fiscal/demo/{company_id}/crear",
        data=_demo_form(request_key),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Simulaci" in response.data

    with app.app_context():
        document = FiscalDemoDocument.query.filter_by(
            company_id=company_id,
            request_key=request_key,
        ).one()
        document_id = document.id
        assert document.status == "simulated"
        assert document.total_amount == Decimal("242.00")

        # The pre-existing ARCA profile stays intact.
        connection = db.session.get(FiscalConnection, connection_id)
        assert connection.issuer_cuit == "20123456786"
        assert connection.status == "pending_credentials"
        assert FiscalConnection.query.filter_by(company_id=company_id).count() == 1
        assert FiscalDocument.query.filter_by(company_id=company_id).count() == 0
        assert BusinessDocument.query.filter_by(company_id=company_id).count() == 0
        assert Sale.query.filter_by(company_id=company_id).count() == 0

    pdf_response = client.get(
        f"/superadmin/fiscal/demo/{company_id}/{document_id}/pdf"
    )
    assert pdf_response.status_code == 200
    assert pdf_response.mimetype == "application/pdf"
    assert pdf_response.data.startswith(b"%PDF")

    # A second active company without a DEMO suffix is also selectable.
    assert client.get(f"/superadmin/fiscal/demo/{second_company_id}").status_code == 200
    # Inactive companies remain excluded.
    assert client.get(f"/superadmin/fiscal/demo/{inactive_company_id}").status_code == 404
    assert client.post(
        f"/superadmin/fiscal/demo/{inactive_company_id}/crear",
        data=_demo_form(),
    ).status_code == 404

    with app.app_context():
        employee = User(
            username="fiscal_demo_tenant_admin",
            email="fiscal-demo-tenant-admin@test.local",
            role="admin",
            active=True,
            company_id=company_id,
        )
        employee.set_password("test-password")
        db.session.add(employee)
        db.session.commit()
        tenant_admin_id = employee.id

    _login(client, tenant_admin_id)
    assert client.get("/superadmin/fiscal/demo").status_code == 403
    assert client.get(f"/superadmin/fiscal/demo/{company_id}").status_code == 403

def test_superadmin_demo_pdf_is_scoped_to_the_selected_active_company(app):
    from app import Company, FiscalDemoDocument, User, db

    with app.app_context():
        company_a = Company(
            name="Empresa A",
            legal_name="EMPRESA A SA",
            active=True,
        )
        company_b = Company(
            name="Empresa B",
            legal_name="EMPRESA B SA",
            active=True,
        )
        db.session.add_all([company_a, company_b])
        db.session.flush()
        superadmin = _superadmin_account()
        document = FiscalDemoDocument(
            company_id=company_a.id,
            created_by_user_id=superadmin.id,
            request_key=str(uuid4()),
            issuer_name_snapshot=company_a.name,
            document_type="presupuesto",
            receiver_name="Cliente ficticio",
            concept="productos",
            items_json='[{"description":"Muestra","quantity":"1","unit_price":"10.00","vat_rate":"0","net_amount":"10.00","vat_amount":"0.00","total_amount":"10.00"}]',
            currency_code="ARS",
            net_amount=Decimal("10.00"),
            vat_amount=Decimal("0.00"),
            total_amount=Decimal("10.00"),
            status="simulated",
        )
        db.session.add(document)
        db.session.commit()
        company_a_id, company_b_id = company_a.id, company_b.id
        document_id, superadmin_id = document.id, superadmin.id

    client = app.test_client()
    _login(client, superadmin_id)
    assert client.get(
        f"/superadmin/fiscal/demo/{company_b_id}/{document_id}/pdf"
    ).status_code == 404
    assert client.get(
        f"/superadmin/fiscal/demo/{company_a_id}/{document_id}/pdf"
    ).status_code == 200



def test_superadmin_sidebar_exposes_fiscal_demo_console():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sidebar = (root / "templates/base_master.html").read_text(encoding="utf-8")

    assert "Simulador Fiscal DEMO" in sidebar
    assert "fiscal_admin.demo_center" in sidebar
    assert "request.endpoint.startswith('fiscal_admin.demo_')" in sidebar



def test_tenant_billing_menu_exposes_simulator_to_every_admin():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    billing_template = (root / "templates/company_billing/business_billing.html").read_text(encoding="utf-8")

    assert "{% if is_admin %}" in billing_template
    assert "company_billing.fiscal_demo_center" in billing_template
    assert "demo_mode_enabled" not in billing_template
