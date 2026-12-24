"""Security regressions for global search visibility."""

import json
import uuid
from datetime import timedelta

from app import (
    Branch,
    CashSession,
    Client,
    Company,
    Product,
    PurchaseOrder,
    Sale,
    Supplier,
    User,
    UserBranchAccess,
    db,
    utcnow,
)


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _search(client, term):
    identity_response = client.get("/api/offline/identity")
    assert identity_response.status_code == 200
    identity = identity_response.get_json()
    nonce = uuid.uuid4().hex
    return client.get(
        "/api/search",
        query_string={"q": term, "_search_nonce": nonce},
        headers={
            "X-Search-Version": "20261221-sec001-2",
            "X-Search-User": identity["userId"],
            "X-Search-Company": identity["companyId"],
            "X-Search-Branch": identity["branchId"],
            "X-Search-Nonce": nonce,
        },
    )


def test_global_search_enforces_module_permission_tenant_branch_and_seller_scope(app):
    company = Company(
        name="Search scope tenant", active=True,
        trial_ends_at=utcnow() + timedelta(days=10),
    )
    other_company = Company(name="Search other tenant", active=True)
    db.session.add_all([company, other_company])
    db.session.flush()

    branch_a = Branch(
        company_id=company.id, name="Casa central", code="SEARCH-A",
        active=True, is_default=True,
    )
    branch_b = Branch(
        company_id=company.id, name="Sucursal secundaria", code="SEARCH-B",
        active=True, is_default=False,
    )
    db.session.add_all([branch_a, branch_b])
    db.session.flush()

    employee = User(
        username="search-scope-employee",
        email="search-scope-employee@example.test",
        password_hash="test-hash",
        role="user",
        active=True,
        company_id=company.id,
        permissions_json=json.dumps(["inventory", "sales", "cash"]),
    )
    other_employee = User(
        username="search-scope-other",
        email="search-scope-other@example.test",
        password_hash="test-hash",
        role="user",
        active=True,
        company_id=company.id,
        permissions_json=json.dumps(["sales"]),
    )
    db.session.add_all([employee, other_employee])
    db.session.flush()
    db.session.add(UserBranchAccess(
        company_id=company.id, user_id=employee.id, branch_id=branch_a.id,
    ))

    db.session.add_all([
        Product(
            company_id=company.id, barcode="SEARCH-PRODUCT-001",
            name="Producto visible de búsqueda", active=True,
            price=10, cost_price=5, stock=1,
        ),
        Product(
            company_id=other_company.id, barcode="SEARCH-PRODUCT-002",
            name="Producto de otro tenant", active=True,
            price=10, cost_price=5, stock=1,
        ),
        Client(
            company_id=company.id, name="Cliente privado de búsqueda",
            active=True, email="client-search@example.test",
        ),
        Client(
            company_id=other_company.id, name="Cliente de otro tenant",
            active=True, email="client-other@example.test",
        ),
    ])

    supplier = Supplier(
        company_id=company.id, name="Proveedor de compras privadas", active=True,
    )
    db.session.add(supplier)
    db.session.flush()
    purchase = PurchaseOrder(
        company_id=company.id, supplier_id=supplier.id,
        branch_id=branch_a.id, status="recibida", total_amount=100,
    )
    db.session.add(purchase)

    own_branch_sale = Sale(
        company_id=company.id, seller_id=employee.id, branch_id=branch_a.id,
        customer="Venta propia sucursal central", total_amount=10,
        status="confirmada",
    )
    other_branch_sale = Sale(
        company_id=company.id, seller_id=employee.id, branch_id=branch_b.id,
        customer="Venta propia otra sucursal", total_amount=20,
        status="confirmada",
    )
    other_seller_sale = Sale(
        company_id=company.id, seller_id=other_employee.id, branch_id=branch_a.id,
        customer="Venta de otro vendedor", total_amount=30,
        status="confirmada",
    )
    own_cash = CashSession(
        company_id=company.id, user_id=employee.id,
        branch_id=branch_a.id, status="abierta",
    )
    other_branch_cash = CashSession(
        company_id=company.id, user_id=employee.id,
        branch_id=branch_b.id, status="abierta",
    )
    other_user_cash = CashSession(
        company_id=company.id, user_id=other_employee.id,
        branch_id=branch_a.id, status="abierta",
    )
    db.session.add_all([
        own_branch_sale, other_branch_sale, other_seller_sale,
        own_cash, other_branch_cash, other_user_cash,
    ])
    db.session.commit()

    own_sale_id = own_branch_sale.id
    other_branch_sale_id = other_branch_sale.id
    other_seller_sale_id = other_seller_sale.id
    own_cash_id = own_cash.id

    client = app.test_client()
    _login(client, employee.id)

    product_response = _search(client, "Producto visible de búsqueda")
    assert product_response.status_code == 200
    assert [row["title"] for row in product_response.get_json()["results"] if row["type"] == "Producto"] == [
        "Producto visible de búsqueda",
    ]

    other_tenant_product = _search(client, "Producto de otro tenant")
    assert other_tenant_product.status_code == 200
    assert other_tenant_product.get_json()["results"] == []

    # The employee has inventory, sales and cash permissions, but no clients or
    # purchases permission; search must not reveal those module records.
    assert _search(client, "Cliente privado de búsqueda").get_json()["results"] == []
    assert _search(client, "Proveedor de compras privadas").get_json()["results"] == []

    own_sale = _search(client, str(own_sale_id))
    assert [row["title"] for row in own_sale.get_json()["results"] if row["type"] == "Venta"] == [
        f"Venta #{own_sale_id}",
    ]
    for hidden_sale_id in (other_branch_sale_id, other_seller_sale_id):
        hidden_sale = _search(client, str(hidden_sale_id))
        assert not any(row["type"] == "Venta" for row in hidden_sale.get_json()["results"])

    cash_response = _search(client, "abierta")
    cash_rows = [row for row in cash_response.get_json()["results"] if row["type"] == "Caja"]
    assert [row["title"] for row in cash_rows] == [f"Caja #{own_cash_id}"]


def test_global_search_superadmin_fails_closed_without_an_active_tenant(app):
    company = Company(name="Search superadmin tenant", active=True)
    superadmin = User(
        username="search-superadmin",
        email="search-superadmin@example.test",
        password_hash="test-hash",
        role="superadmin",
        active=True,
        company_id=company.id,
    )
    db.session.add_all([company, superadmin])
    db.session.flush()
    db.session.add(Product(
        company_id=company.id, barcode="SEARCH-SUPERADMIN-001",
        name="Producto tenant superadmin", active=True,
        price=10, cost_price=5, stock=1,
    ))
    db.session.commit()

    client = app.test_client()
    _login(client, superadmin.id)
    identity_response = client.get("/api/offline/identity")
    search_response = client.get("/api/search?q=Producto%20tenant%20superadmin")
    assert identity_response.status_code == 403
    assert search_response.status_code == 403
