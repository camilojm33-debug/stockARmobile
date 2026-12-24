import csv
from decimal import Decimal
from io import BytesIO, StringIO
from urllib.parse import urlsplit

import pytest
from flask import url_for
from openpyxl import load_workbook

from app import Client, Company, Product, ProductModification, User, db
from stockarmobile.helpers.strings import is_safe_relative_redirect


@pytest.fixture
def authenticated_tenant_client(app):
    with app.app_context():
        company = Company(name="Empresa seguridad QA", active=True)
        db.session.add(company)
        db.session.flush()
        user = User(
            username="security_qa_admin",
            email="security-qa@example.com",
            role="admin",
            active=True,
            company_id=company.id,
        )
        user.set_password("test-password-123")
        db.session.add(user)
        db.session.commit()

    client = app.test_client()
    response = client.post(
        "/auth/login",
        data={"username": "security_qa_admin", "password": "test-password-123"},
    )
    assert response.status_code in (301, 302)
    return client


@pytest.mark.parametrize(
    "target",
    [
        "https://attacker.example/path",
        "//attacker.example/path",
        "///attacker.example/path",
        r"/\attacker.example/path",
        "/%2f%2fattacker.example/path",
        "/%252f%252fattacker.example/path",
        "/%5c%5cattacker.example/path",
        "javascript:alert(1)",
    ],
)
def test_redirect_validator_rejects_external_and_ambiguous_destinations(target):
    assert not is_safe_relative_redirect(target)


@pytest.mark.parametrize(
    "target",
    [
        "/productos",
        "/clientes?page=2",
        "/dashboard/stats#ventas",
    ],
)
def test_redirect_validator_allows_internal_paths(target):
    assert is_safe_relative_redirect(target)


def test_login_rejects_triple_slash_next(authenticated_tenant_client, app):
    response = authenticated_tenant_client.post(
        "/auth/login?next=///attacker.example/path",
        data={"username": "security_qa_admin", "password": "test-password-123"},
    )

    with app.test_request_context():
        expected_location = url_for("dashboard.index")
    assert response.status_code in (301, 302)
    assert response.headers["Location"] == expected_location
    assert not urlsplit(response.headers["Location"]).netloc


def test_login_preserves_a_valid_internal_next(authenticated_tenant_client):
    response = authenticated_tenant_client.post(
        "/auth/login?next=/productos",
        data={"username": "security_qa_admin", "password": "test-password-123"},
    )

    assert response.status_code in (301, 302)
    assert response.headers["Location"] == "/productos"


def test_tour_completion_rejects_triple_slash_next(authenticated_tenant_client, app):
    response = authenticated_tenant_client.post(
        "/dashboard/tour/complete",
        data={"next": "///attacker.example/path"},
    )

    with app.test_request_context():
        expected_location = url_for("dashboard.index")
    assert response.status_code in (301, 302)
    assert response.headers["Location"] == expected_location


def test_tour_completion_preserves_a_valid_internal_next(authenticated_tenant_client):
    response = authenticated_tenant_client.post(
        "/dashboard/tour/complete",
        data={"next": "/productos"},
    )

    assert response.status_code in (301, 302)
    assert response.headers["Location"] == "/productos"


def test_report_client_exports_keep_formula_like_user_values_literal(
    authenticated_tenant_client,
    app,
):
    unsafe_values = [
        "=1+1",
        "+1+1",
        "-1+1",
        "@SUM(1,1)",
        " =1+1",
        "\t=1+1",
        "\r=1+1",
        "\n=1+1",
        "\ttexto",
        "\rtexto",
        "\ntexto",
    ]
    with app.app_context():
        company = Company.query.filter_by(name="Empresa seguridad QA").one()
        db.session.add_all([
            Client(
                company_id=company.id,
                name=value,
                balance=Decimal("123.45"),
                credit_limit=Decimal("50.00"),
                active=True,
            )
            for value in unsafe_values
        ])
        db.session.add(
            Client(
                company_id=company.id,
                name="Cliente legítimo",
                balance=Decimal("10.50"),
                credit_limit=Decimal("20.00"),
                active=True,
            )
        )
        db.session.commit()

    csv_response = authenticated_tenant_client.get("/reportes/clientes.csv")
    assert csv_response.status_code == 200
    csv_rows = list(csv.reader(StringIO(csv_response.get_data(as_text=True))))
    csv_names = [row[1] for row in csv_rows[1:] if len(row) > 1]
    for value in unsafe_values:
        assert "'" + value in csv_names
    assert "Cliente legítimo" in csv_names

    xlsx_response = authenticated_tenant_client.get("/reportes/clientes.xlsx")
    assert xlsx_response.status_code == 200
    workbook = load_workbook(BytesIO(xlsx_response.data), data_only=False)
    sheet = workbook.active
    rows_by_name = {
        row[1].value: row
        for row in sheet.iter_rows(min_row=2)
        if row[1].value is not None
    }
    for value in unsafe_values:
        expected_xlsx_value = value.replace("\r", "\n")
        cell = rows_by_name[expected_xlsx_value][1]
        assert cell.value == expected_xlsx_value
        assert cell.data_type == "s"
    legitimate = rows_by_name["Cliente legítimo"]
    assert legitimate[1].value == "Cliente legítimo"
    assert legitimate[1].data_type == "s"
    assert Decimal(str(legitimate[4].value)) == Decimal("10.50")
    assert Decimal(str(legitimate[5].value)) == Decimal("20.00")
    workbook.close()


def test_product_xlsx_export_keeps_user_text_as_text(authenticated_tenant_client, app):
    unsafe_values = [
        "=1+1",
        "+1+1",
        "-1+1",
        "@SUM(1,1)",
        "\t=1+1",
        "\r=1+1",
        "\n=1+1",
        " =1+1",
    ]
    with app.app_context():
        company = Company.query.filter_by(name="Empresa seguridad QA").one()
        product = Product(
            company_id=company.id,
            barcode=unsafe_values[0],
            name=unsafe_values[1],
            category=unsafe_values[2],
            brand=unsafe_values[3],
            supplier=unsafe_values[4],
            sale_type=unsafe_values[5],
            unit_measure=unsafe_values[6],
            active=True,
        )
        db.session.add(product)
        db.session.add(
            Product(
                company_id=company.id,
                barcode="SKU-LEGITIMO",
                name="Producto legítimo ñ á",
                category="Bebidas",
                brand="Marca",
                supplier="Proveedor",
                sale_type="unidad",
                unit_measure="u",
                active=True,
            )
        )
        db.session.add(
            Product(
                company_id=company.id,
                barcode="SKU-PREFIJO-ESPACIO",
                name=unsafe_values[7],
                category="Bebidas",
                brand="Marca",
                supplier="Proveedor",
                sale_type="unidad",
                unit_measure="u",
                active=True,
            )
        )
        db.session.commit()

    response = authenticated_tenant_client.get("/productos/export.xlsx")
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.data), data_only=False)
    sheet = workbook.active
    rows_by_barcode = {
        row[0].value: row
        for row in sheet.iter_rows(min_row=2)
    }

    unsafe_row = rows_by_barcode[unsafe_values[0]]
    for column, expected in zip((1, 2, 3, 4, 5, 10, 11), unsafe_values):
        cell = unsafe_row[column - 1]
        assert cell.value == expected.replace("\r", "\n")
        assert cell.data_type == "s"

    legitimate_row = rows_by_barcode["SKU-LEGITIMO"]
    assert legitimate_row[1].value == "Producto legítimo ñ á"
    assert legitimate_row[1].data_type == "s"
    assert legitimate_row[5].value == 0
    space_prefixed_row = rows_by_barcode["SKU-PREFIJO-ESPACIO"]
    assert space_prefixed_row[1].value == unsafe_values[7]
    assert space_prefixed_row[1].data_type == "s"
    workbook.close()


def test_product_kardex_xlsx_keeps_user_detail_as_text(authenticated_tenant_client, app):
    malicious_detail = '=HYPERLINK("https://attacker.example","open")'
    with app.app_context():
        company = Company.query.filter_by(name="Empresa seguridad QA").one()
        product = Product(
            company_id=company.id,
            barcode="SKU-KARDEX",
            name="Producto kardex",
            active=True,
        )
        db.session.add(product)
        db.session.flush()
        db.session.add(
            ProductModification(
                product_id=product.id,
                company_id=company.id,
                action="nota",
                detail=malicious_detail,
            )
        )
        db.session.commit()
        product_id = product.id

    response = authenticated_tenant_client.get(
        f"/productos/{product_id}/kardex/export.xlsx"
    )
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.data), data_only=False)
    cell = workbook.active["C2"]
    assert cell.value == malicious_detail
    assert cell.data_type == "s"
    workbook.close()


@pytest.mark.parametrize(
    "target",
    [
        "https://attacker.example/path",
        "//attacker.example/path",
        "///attacker.example/path",
        r"/\\attacker.example/path",
        "/%2f%2fattacker.example/path",
        "/%252f%252fattacker.example/path",
        "/%5c%5cattacker.example/path",
        "/%25255c%25255cattacker.example/path",
        "javascript:alert(1)",
    ],
)
@pytest.mark.parametrize("source", ["query", "form"])
def test_saas_redirect_back_rejects_external_and_ambiguous_destinations(app, target, source):
    from saas import _redirect_back

    if source == "query":
        request_context = app.test_request_context("/", query_string={"next": target})
    else:
        request_context = app.test_request_context("/", method="POST", data={"next": target})

    with request_context:
        response = _redirect_back(default_endpoint="dashboard.index")
        assert response.status_code == 302
        assert response.headers["Location"] == url_for("dashboard.index")


@pytest.mark.parametrize("source", ["query", "form"])
def test_saas_redirect_back_preserves_valid_internal_destinations(app, source):
    from saas import _redirect_back

    target = "/clientes?page=2"
    if source == "query":
        request_context = app.test_request_context("/", query_string={"next": target})
    else:
        request_context = app.test_request_context("/", method="POST", data={"next": target})

    with request_context:
        response = _redirect_back(default_endpoint="dashboard.index")
        assert response.status_code == 302
        assert response.headers["Location"] == target

def test_public_demo_is_unavailable_in_production(app, monkeypatch):
    import auth as auth_module

    app.config["IS_PRODUCTION_ENV"] = True
    monkeypatch.setattr(
        auth_module,
        "_ensure_demo_account",
        lambda: pytest.fail("La cuenta demo no debe inicializarse en producción"),
    )

    response = app.test_client().get("/auth/demo")

    assert response.status_code == 404


def test_public_demo_remains_available_outside_production(app, monkeypatch):
    import auth as auth_module

    app.config["IS_PRODUCTION_ENV"] = False
    monkeypatch.setattr(auth_module, "_ensure_demo_account", lambda: object())
    monkeypatch.setattr(auth_module, "_login_user_and_bind_company", lambda *_args, **_kwargs: None)

    client = app.test_client()
    response = client.get("/auth/demo")

    assert response.status_code in (301, 302)
    with client.session_transaction() as session:
        assert session["demo_mode"] is True
        assert session["guided_tour_pending"] is True


def test_register_form_preserves_legacy_password_compatibility(app):
    from app import RegisterForm

    with app.app_context():
        legacy_password_form = RegisterForm(
            data={"username": "Comercio QA", "email": "qa@example.com", "password": "1234567"},
            meta={"csrf": False},
        )
        too_short_form = RegisterForm(
            data={"username": "Comercio QA", "email": "qa@example.com", "password": "12345"},
            meta={"csrf": False},
        )

        assert legacy_password_form.validate()
        assert not too_short_form.validate()


def test_registration_requires_eight_characters_for_new_accounts(app):
    email = "new-password-policy@example.com"
    response = app.test_client().post(
        "/auth/register",
        data={
            "username": "Comercio QA",
            "email": email,
            "password": "1234567",
            "selected_plan": "trial",
            "accept_legal_terms": "1",
        },
    )

    assert response.status_code == 200
    with app.app_context():
        assert User.query.filter_by(email=email).first() is None


def test_sales_csv_and_xlsx_exports_keep_customer_text_literal(
    authenticated_tenant_client,
    app,
):
    from app import Sale

    unsafe_values = [
        "=1+1",
        "+1+1",
        "-1+1",
        "@SUM(1,1)",
        " =1+1",
        "\t=1+1",
        "\r=1+1",
        "\n=1+1",
        "\ttexto",
    ]
    with app.app_context():
        company = Company.query.filter_by(name="Empresa seguridad QA").one()
        db.session.add_all([
            Sale(
                company_id=company.id,
                customer=value,
                subtotal=Decimal("10.00"),
                discount=Decimal("1.00"),
                tax=Decimal("1.89"),
                total_amount=Decimal("10.89"),
                status="confirmada",
            )
            for value in unsafe_values
        ])
        db.session.commit()

    csv_response = authenticated_tenant_client.get("/ventas/exportar-ventas/csv")
    assert csv_response.status_code == 200
    csv_rows = list(csv.reader(StringIO(csv_response.get_data(as_text=True))))
    csv_customers = [row[1] for row in csv_rows[1:] if len(row) > 1]
    for value in unsafe_values:
        assert "'" + value in csv_customers

    xlsx_response = authenticated_tenant_client.get("/ventas/exportar-ventas/excel")
    assert xlsx_response.status_code == 200
    workbook = load_workbook(BytesIO(xlsx_response.data), data_only=False)
    sheet = workbook.active
    rows_by_customer = {
        row[1].value: row
        for row in sheet.iter_rows(min_row=2)
        if row[1].value is not None
    }
    for value in unsafe_values:
        expected = value.replace("\r\n", "\n").replace("\r", "\n")
        row = rows_by_customer[expected]
        assert row[1].value == expected
        assert row[1].data_type == "s"
        assert row[2].data_type == "n"
        assert row[3].data_type == "n"
        assert row[4].data_type == "n"
    workbook.close()


def test_supplier_purchase_xlsx_export_keeps_user_text_literal(
    authenticated_tenant_client,
    app,
):
    from app import Product, PurchaseItem, PurchaseOrder, Supplier

    unsafe_supplier = "=1+1"
    unsafe_product = "@SUM(1,1)"
    unsafe_status = "-1+1"
    unsafe_note = "\t=1+1"

    with app.app_context():
        company = Company.query.filter_by(name="Empresa seguridad QA").one()
        supplier = Supplier(
            company_id=company.id,
            name=unsafe_supplier,
            active=True,
        )
        product = Product(
            company_id=company.id,
            barcode="SECURITY-PURCHASE-001",
            name=unsafe_product,
            active=True,
            stock=5,
            cost_price=Decimal("2.00"),
            price=Decimal("3.00"),
        )
        db.session.add_all([supplier, product])
        db.session.flush()
        purchase = PurchaseOrder(
            company_id=company.id,
            supplier_id=supplier.id,
            status=unsafe_status,
            subtotal=Decimal("8.125"),
            total_amount=Decimal("8.125"),
            note=unsafe_note,
        )
        db.session.add(purchase)
        db.session.flush()
        db.session.add(PurchaseItem(
            purchase_order_id=purchase.id,
            product_id=product.id,
            quantity=2.5,
            unit_cost=Decimal("3.25"),
        ))
        supplier_id = supplier.id
        db.session.commit()

    response = authenticated_tenant_client.get(
        f"/compras/proveedores/{supplier_id}/compras/export.xlsx"
    )
    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.data), data_only=False)
    sheet = workbook.active
    row = next(sheet.iter_rows(min_row=2, max_row=2))

    for column, expected in (
        (3, unsafe_supplier),
        (4, unsafe_product),
        (9, unsafe_status),
        (10, unsafe_note),
    ):
        cell = row[column - 1]
        normalized = expected.replace("\r\n", "\n").replace("\r", "\n")
        assert cell.value == normalized
        assert cell.data_type == "s"

    for column in (5, 6, 7, 8):
        assert row[column - 1].data_type == "n"
    assert float(row[4].value) == 2.5
    assert float(row[5].value) == 3.25
    workbook.close()


def test_cash_csv_and_xlsx_exports_keep_user_text_literal(
    authenticated_tenant_client,
    app,
):
    from app import CashSession

    with app.app_context():
        company = Company.query.filter_by(name="Empresa seguridad QA").one()
        user = User.query.filter_by(username="security_qa_admin").one()
        cash_session = CashSession(
            company_id=company.id,
            user_id=user.id,
            status="=1+1",
            note="\ttexto",
            opening_amount=Decimal("30.00"),
        )
        db.session.add(cash_session)
        db.session.commit()
        cash_session_id = cash_session.id

    csv_response = authenticated_tenant_client.get("/caja/exportar-csv")
    assert csv_response.status_code == 200
    csv_rows = list(csv.reader(StringIO(csv_response.get_data(as_text=True))))
    csv_row = next(row for row in csv_rows[1:] if row and row[0] == str(cash_session_id))
    assert csv_row[6] == "'=1+1"
    assert csv_row[19] == "'\ttexto"

    xlsx_response = authenticated_tenant_client.get("/caja/exportar-excel")
    assert xlsx_response.status_code == 200
    workbook = load_workbook(BytesIO(xlsx_response.data), data_only=False)
    sheet = workbook.active
    row = next(
        row for row in sheet.iter_rows(min_row=2)
        if row[0].value == cash_session_id
    )
    assert row[6].value == "=1+1"
    assert row[6].data_type == "s"
    assert row[7].data_type == "n"
    workbook.close()
