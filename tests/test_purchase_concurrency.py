from types import SimpleNamespace

import app as stock_app
import pytest

from purchases import _apply_product_purchase_totals


@pytest.mark.parametrize(
    ("paid", "secondary", "new_total", "accepted"),
    [(None, None, 80, True), (40, 30, 80, True), (40, 30, 70, True),
     (40, 30, 69, False), (1.01, 0, 1.005, True)],
)
def test_purchase_edit_respects_recorded_payments(app, paid, secondary, new_total, accepted):
    from decimal import Decimal, ROUND_HALF_UP
    from app import Company, Product, PurchaseItem, PurchaseOrder, Supplier, User, db
    from stockarmobile.supplier_purchase_payments import PurchasePaymentDetail

    company = Company(name="Purchase payment test", active=True)
    db.session.add(company)
    db.session.flush()
    user = User(username="purchase-payment-test", email="purchase-payment@example.test",
                password_hash="test-hash", role="admin", active=True, company_id=company.id)
    supplier = Supplier(name="Proveedor", company_id=company.id, active=True)
    product = Product(company_id=company.id, barcode="PURCH-PAY-1", name="Producto",
                      stock=1, cost_price=100, price=150, active=True)
    db.session.add_all([user, supplier, product])
    db.session.flush()
    purchase = PurchaseOrder(company_id=company.id, supplier_id=supplier.id,
                             subtotal=100, total_amount=100, status="recibida")
    db.session.add(purchase)
    db.session.flush()
    db.session.add(PurchaseItem(purchase_order_id=purchase.id, product_id=product.id,
                                quantity=1, unit_cost=100))
    if paid is not None:
        db.session.add(PurchasePaymentDetail(
            purchase_order_id=purchase.id, company_id=company.id,
            paid_amount=Decimal(str(paid)), secondary_paid_amount=Decimal(str(secondary)),
        ))
    db.session.commit()
    user_id, supplier_id, purchase_id, product_id = user.id, supplier.id, purchase.id, product.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    response = client.post(
        f"/compras/proveedores/{supplier_id}/compras/{purchase_id}/editar",
        data={"product_id": str(product_id), "quantity": "1", "unit_cost": str(new_total)},
        follow_redirects=True,
    )
    assert response.status_code == 200
    db.session.expire_all()
    actual = db.session.get(PurchaseOrder, purchase_id)
    expected = Decimal(str(new_total if accepted else 100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert actual.total_amount == expected
    if isinstance(new_total, int):
        assert db.session.get(Product, product_id).cost_price == (new_total if accepted else 100)
    if not accepted:
        assert "inferior a los pagos ya registrados" in response.get_data(as_text=True)
        detail = PurchasePaymentDetail.query.filter_by(purchase_order_id=purchase_id).one()
        assert detail.paid_amount + detail.secondary_paid_amount == Decimal(70)


def test_purchase_edit_keeps_company_and_branch_scope(app, monkeypatch):
    from app import Branch, Company, PurchaseOrder, Supplier, User, db

    company = Company(name="Own company", active=True)
    foreign_company = Company(name="Other company", active=True)
    db.session.add_all([company, foreign_company])
    db.session.flush()
    user = User(username="scoped-purchase", email="scoped-purchase@example.test",
                password_hash="test-hash", role="admin", active=True, company_id=company.id)
    branch_a = Branch(company_id=company.id, name="A", code="A", active=True)
    branch_b = Branch(company_id=company.id, name="B", code="B", active=True)
    supplier = Supplier(name="Own supplier", company_id=company.id, active=True)
    foreign_supplier = Supplier(name="Foreign supplier", company_id=foreign_company.id, active=True)
    db.session.add_all([user, branch_a, branch_b, supplier, foreign_supplier])
    db.session.flush()
    other_branch_purchase = PurchaseOrder(
        company_id=company.id, supplier_id=supplier.id, branch_id=branch_b.id,
        subtotal=100, total_amount=100,
    )
    foreign_purchase = PurchaseOrder(
        company_id=foreign_company.id, supplier_id=foreign_supplier.id,
        subtotal=100, total_amount=100,
    )
    db.session.add_all([other_branch_purchase, foreign_purchase])
    db.session.commit()
    monkeypatch.setattr("stockarmobile.branch_context.get_active_branch_id_for_company",
                        lambda _company_id, **_kwargs: branch_a.id)
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    for supplier_id, purchase_id in (
        (supplier.id, other_branch_purchase.id), (foreign_supplier.id, foreign_purchase.id),
    ):
        response = client.post(f"/compras/proveedores/{supplier_id}/compras/{purchase_id}/editar")
        assert response.status_code == 404
    db.session.expire_all()
    assert db.session.get(PurchaseOrder, other_branch_purchase.id).total_amount == 100
    assert db.session.get(PurchaseOrder, foreign_purchase.id).total_amount == 100


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.populate_existing_called = False
        self.filter_calls = 0
        self.order_by_called = False

    def filter(self, *_args, **_kwargs):
        self.filter_calls += 1
        return self

    def order_by(self, *_args, **_kwargs):
        self.order_by_called = True
        return self

    def with_for_update(self):
        return self

    def populate_existing(self):
        self.populate_existing_called = True
        return self

    def all(self):
        return self.rows


class _FakeSession:
    def __init__(self, locked_rows):
        self.locked_rows = locked_rows
        self.lock_called = False
        self.last_query = None

    def query(self, _model):
        self.last_query = _FakeQuery(self.locked_rows)
        return self.last_query


def test_purchase_totals_lock_product_rows_before_mutation(monkeypatch):
    stale = SimpleNamespace(id=1, company_id=7, stock=10.0, cost_price=5.0, price=10.0, margin=0.0, profit_percent=0.0)
    locked = SimpleNamespace(id=1, company_id=7, stock=20.0, cost_price=6.0, price=10.0, margin=0.0, profit_percent=0.0)
    session = _FakeSession([locked])
    monkeypatch.setattr(stock_app, "db", SimpleNamespace(session=session))

    _apply_product_purchase_totals({
        1: [stale, 2.0, 20.0],
    }, company_id=7)

    # The calculation must use the freshly locked database row, not the stale
    # object loaded before the transaction acquired the row lock.
    assert locked.stock == 22.0
    assert locked.cost_price == (20.0 * 6.0 + 20.0) / 22.0
    assert session.last_query.populate_existing_called is True
    assert session.last_query.order_by_called is True
    assert session.last_query.filter_calls == 1
    assert stale.stock == 10.0



def test_purchase_product_lock_refreshes_stock_and_scopes_to_company(app):
    from sqlalchemy import update
    from app import Company, Product, db
    from purchases import _lock_purchase_products

    with app.app_context():
        company = Company(name="Purchase lock company", active=True)
        foreign_company = Company(name="Foreign purchase lock company", active=True)
        db.session.add_all([company, foreign_company])
        db.session.flush()
        product = Product(
            company_id=company.id, barcode="PURCHASE-LOCK-001", name="Producto propio",
            stock=10, cost_price=5, price=10, active=True,
        )
        foreign = Product(
            company_id=foreign_company.id, barcode="PURCHASE-LOCK-002", name="Producto ajeno",
            stock=50, cost_price=25, price=40, active=True,
        )
        db.session.add_all([product, foreign])
        db.session.commit()

        own_id, foreign_id = product.id, foreign.id
        stale_product = db.session.get(Product, own_id)
        assert stale_product.stock == 10
        db.session.execute(
            update(Product).where(Product.id == own_id).values(stock=4, cost_price=8)
            .execution_options(synchronize_session=False)
        )
        assert stale_product.stock == 10

        locked = _lock_purchase_products(company.id, [foreign_id, own_id, own_id])
        assert list(locked) == [own_id]
        assert locked[own_id].stock == 4
        assert locked[own_id].cost_price == 8
        assert foreign_id not in locked
        db.session.rollback()


def test_ai_invoice_purchase_refreshes_locked_product_and_requires_sha256(app):
    import pytest
    from sqlalchemy import update
    from app import Company, Product, Supplier, User, db
    from services.invoice_purchase_service import InvoicePurchaseError, InvoicePurchaseService

    with app.app_context():
        company = Company(name="AI invoice purchase locking", active=True)
        db.session.add(company)
        db.session.flush()
        supplier = Supplier(name="Proveedor IA lock", company_id=company.id, active=True)
        user = User(
            username="ai-invoice-lock-admin",
            email="ai-invoice-lock-admin@example.test",
            password_hash="test-hash",
            role="admin",
            active=True,
            company_id=company.id,
        )
        product = Product(
            company_id=company.id, barcode="AI-INV-LOCK-001", name="Producto factura",
            stock=5, cost_price=10, price=20, active=True,
        )
        db.session.add_all([supplier, product, user])
        db.session.commit()

        product_id, supplier_id, user_id = product.id, supplier.id, user.id
        stale_product = db.session.get(Product, product_id)
        db.session.execute(
            update(Product).where(Product.id == product_id)
            .values(stock=3, cost_price=8)
            .execution_options(synchronize_session=False)
        )
        assert stale_product.stock == 5

        invoice = {
            "status": "LISTA_PARA_CONFIRMAR",
            "document_hash": "a" * 64,
            "currency": "ARS",
            "subtotal": "12",
            "tax": "0",
            "total": "12",
            "supplier_match": {"status": "MATCH_EXACTO", "supplier_id": supplier_id},
            "matches": [{
                "line_number": 1,
                "matching_status": "MATCH_EXACTO",
                "product_id": product_id,
                "quantity": "1",
                "unit_cost": "12",
                "line_total": "12",
            }],
        }
        result = InvoicePurchaseService.confirm(
            company_id=company.id,
            user_id=user_id,
            invoice=invoice,
            conversation=None,
            branch_id=None,
        )
        assert result["status"] == "APLICADA"
        assert stale_product.stock == 4
        assert stale_product.cost_price == 9

        replay_invoice = {
            **invoice,
            "status": "LISTA_PARA_CONFIRMAR",
        }
        replay_result = InvoicePurchaseService.confirm(
            company_id=company.id,
            user_id=user_id,
            invoice=replay_invoice,
            conversation=None,
            branch_id=None,
        )
        assert replay_result["duplicate"] is True
        assert replay_result["purchase_order_id"] == result["purchase_order_id"]
        assert Product.query.filter_by(id=product_id).first().stock == 4

        no_hash_invoice = {
            **invoice,
            "status": "LISTA_PARA_CONFIRMAR",
            "document_hash": None,
        }
        with pytest.raises(InvoicePurchaseError, match="SHA-256"):
            InvoicePurchaseService.confirm(
                company_id=company.id,
                user_id=user_id,
                invoice=no_hash_invoice,
                conversation=None,
                branch_id=None,
            )
        assert Product.query.filter_by(id=product_id).first().stock == 4
        db.session.rollback()



def test_purchase_create_keeps_legacy_branchless_form_and_deduplicates_replay(app):
    from app import (
        Company,
        Product,
        PurchaseCreationRequest,
        PurchaseOrder,
        PurchaseItem,
        User,
        db,
    )

    company = Company(name="Purchase idempotency legacy", active=True)
    db.session.add(company)
    db.session.flush()
    user = User(
        username="purchase-idempotency-legacy",
        email="purchase-idempotency-legacy@example.test",
        password_hash="test-hash",
        role="admin",
        active=True,
        company_id=company.id,
    )
    product = Product(
        company_id=company.id,
        barcode="PURCHASE-IDEMPOTENCY-001",
        name="Producto compra",
        stock=5,
        cost_price=10,
        price=20,
        active=True,
    )
    db.session.add_all([user, product])
    db.session.commit()

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True

    page = client.get("/compras/")
    assert page.status_code == 200
    page_html = page.get_data(as_text=True)
    assert 'name="purchase_user_id"' in page_html
    assert 'name="purchase_company_id"' in page_html
    assert 'name="purchase_branch_id"' in page_html
    assert 'name="purchase_request_key"' in page_html

    form_data = {
        "purchase_user_id": str(user.id),
        "purchase_company_id": str(company.id),
        "purchase_branch_id": "",
        "purchase_request_key": "legacy-purchase-request-001",
        "product_id[]": str(product.id),
        "quantity[]": "2",
        "unit_cost[]": "12.50",
        "note": "Compra de prueba",
    }
    first = client.post("/compras/", data=form_data)
    assert first.status_code == 302

    db.session.expire_all()
    order = PurchaseOrder.query.filter_by(company_id=company.id).one()
    assert order.branch_id is None
    item = PurchaseItem.query.filter_by(purchase_order_id=order.id).one()
    assert item.quantity == 2
    assert float(item.unit_cost) == 12.5
    assert float(db.session.get(Product, product.id).stock) == 7

    replay = client.post("/compras/", data=form_data)
    assert replay.status_code == 302
    db.session.expire_all()
    assert PurchaseOrder.query.filter_by(company_id=company.id).count() == 1
    assert PurchaseItem.query.filter_by(purchase_order_id=order.id).count() == 1
    assert PurchaseCreationRequest.query.filter_by(
        request_key="legacy-purchase-request-001",
        company_id=company.id,
    ).one().purchase_id == order.id

    # Simulate restoring an older commercial snapshot that lost the local
    # idempotency row. The independent journal must still prevent a second
    # purchase and a second stock increase.
    request_record = PurchaseCreationRequest.query.filter_by(
        request_key="legacy-purchase-request-001",
        company_id=company.id,
    ).one()
    db.session.delete(request_record)
    db.session.commit()
    restored_replay = client.post("/compras/", data=form_data)
    assert restored_replay.status_code == 409
    assert restored_replay.get_json()["code"] == "purchase_journal_recovery_required"
    db.session.expire_all()
    assert PurchaseOrder.query.filter_by(company_id=company.id).count() == 1
    assert float(db.session.get(Product, product.id).stock) == 7

    # A tab opened before this deployment has no new context fields or purchase
    # key. The existing offline UUID is accepted as its idempotency key.
    legacy_form = {
        "offline_uuid": "offline_legacy_purchase_request_001",
        "product_id[]": str(product.id),
        "quantity[]": "1",
        "unit_cost[]": "15",
        "note": "Formulario abierto antes de actualizar",
    }
    legacy_first = client.post("/compras/", data=legacy_form)
    assert legacy_first.status_code == 302
    legacy_replay = client.post("/compras/", data=legacy_form)
    assert legacy_replay.status_code == 302

    db.session.expire_all()
    assert PurchaseOrder.query.filter_by(company_id=company.id).count() == 2
    assert float(db.session.get(Product, product.id).stock) == 8
    legacy_record = PurchaseCreationRequest.query.filter_by(
        request_key="offline_legacy_purchase_request_001",
        company_id=company.id,
    ).one()
    assert legacy_record.purchase_id is not None
