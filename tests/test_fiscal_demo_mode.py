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
    assert b"no se conecta a ARCA" in center.data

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


def test_demo_simulator_is_not_available_to_real_companies_or_non_admin_users(app, monkeypatch):
    from app import Company, FiscalConnection, User, db

    with app.app_context():
        company = Company(
            name="Empresa real",
            legal_name="EMPRESA REAL",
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
        db.session.commit()
        company_id, admin_id = company.id, admin.id

    monkeypatch.setattr(
        "app.get_company_access_state",
        lambda company_id: {"status": "active", "can_access": True, "reason": ""},
    )
    client = app.test_client()
    _login(client, admin_id)
    assert client.get("/admin/facturacion/demo").status_code == 404
    assert client.post(
        "/admin/facturacion/demo/crear",
        data=_demo_form(),
    ).status_code == 404

    with app.app_context():
        company = db.session.get(Company, company_id)
        company.name = "Empresa real - DEMO"
        company.legal_name = "EMPRESA REAL - DEMO"
        db.session.commit()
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
