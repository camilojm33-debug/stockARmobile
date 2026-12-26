from decimal import Decimal
from types import SimpleNamespace

import app as stock_app
import services.sales.sale_service as sale_service_module

from services.sales import AuditService, InventoryService, PricingService, SaleService, TotalsService, ValidationService


class _FakeProduct:
    def __init__(self, product_id, company_id=1, stock=10, price="100.00", discount="0.00", name="Prod", unit_measure="u"):
        self.id = product_id
        self.company_id = company_id
        self.stock = stock
        self.price = Decimal(str(price))
        self.discount = Decimal(str(discount))
        self.name = name
        self.unit_measure = unit_measure


def test_validation_service_checkout_token_and_comprobante_payload():
    assert ValidationService.clean_comprobante_type("FACTURA_A") == "factura_a"
    assert ValidationService.clean_comprobante_type("FACTURA_E") == "factura_e"
    assert ValidationService.clean_comprobante_type("invalid") is None

    payload = {
        "document_type": "factura_b",
        "observacion_comprobante": "  observacion larga  ",
    }
    requiere, tipo, obs = ValidationService.resolve_comprobante_payload(payload)
    assert requiere is True
    assert tipo == "factura_b"
    assert obs == "observacion larga"

    assert ValidationService.requires_identified_client(payload, requiere, tipo) is True

    export_payload = {"document_type": "factura_e"}
    export_required, export_type, _ = ValidationService.resolve_comprobante_payload(export_payload)
    assert export_required is True
    assert export_type == "factura_e"
    assert ValidationService.requires_identified_client(export_payload, export_required, export_type) is False

    assert ValidationService.sanitize_checkout_token("abc_123") == "abc_123"


def test_inventory_service_calculate_lines_ok_and_failures():
    current_user = SimpleNamespace(company_id=1, role="admin")
    products = {
        1: _FakeProduct(1, company_id=1, stock=5, price="50.00", discount="2.00", name="A"),
        2: _FakeProduct(2, company_id=1, stock=20, price="10.00", discount="0.50", name="B"),
    }

    def fetch_products(ids):
        return {i: products[i] for i in ids if i in products}

    lines = InventoryService.calculate_lines(
        items={"1": 2, "2": 3},
        current_user=current_user,
        fetch_products_func=fetch_products,
        discount_overrides={"2": "1.00"},
    )
    assert len(lines) == 2
    assert lines[0]["product"].id == 1
    assert lines[1]["discount"] == Decimal("3.00")

    try:
        InventoryService.calculate_lines(
            items={"1": 100},
            current_user=current_user,
            fetch_products_func=fetch_products,
        )
        assert False, "Expected stock insufficiency"
    except ValueError as exc:
        assert "Stock insuficiente" in str(exc)


def test_totals_and_pricing_services_keep_shapes():
    lines = [
        {"price": Decimal("100.00"), "quantity": 2, "line_discount": Decimal("5.00")},
        {"price": Decimal("50.00"), "quantity": 1, "line_discount": Decimal("0.00")},
    ]
    totals = TotalsService.calculate(lines, general_discount=Decimal("10.00"), surcharge=Decimal("0.00"))
    assert totals["subtotal"] == Decimal("250.00")
    assert totals["line_discount_total"] == Decimal("5.00")
    assert totals["general_discount"] == Decimal("10.00")
    assert totals["total"] == Decimal("235.00")

    totals2 = PricingService.calculate(lines=lines, data={"descuento_general": "10", "recargo": "0"})
    assert totals2["total"] == Decimal("235.00")


def test_totals_support_structured_percentage_and_fixed_adjustments():
    lines = [{"price": Decimal("100000.00"), "quantity": 1, "line_discount": Decimal("0.00")}]

    percentage = TotalsService.calculate(
        lines,
        discount_type="percentage",
        discount_value=Decimal("30.00"),
        discount_reason="Cliente mayorista",
        surcharge_type="percentage",
        surcharge_value=Decimal("15.00"),
        surcharge_reason="Pago con tarjeta",
    )
    assert percentage["general_discount"] == Decimal("30000.00")
    assert percentage["surcharge"] == Decimal("10500.00")
    assert percentage["total"] == Decimal("80500.00")
    assert percentage["discount_adjustment"]["reason"] == "Cliente mayorista"
    assert percentage["surcharge_adjustment"]["reason"] == "Pago con tarjeta"

    fixed = TotalsService.calculate(
        lines,
        surcharge_type="fixed",
        surcharge_value=Decimal("5000.00"),
        surcharge_reason="Envío",
    )
    assert fixed["surcharge"] == Decimal("5000.00")
    assert fixed["total"] == Decimal("105000.00")


def test_manual_discount_payload_is_never_trusted_as_applied_amount():
    lines = [{"price": Decimal("100.00"), "quantity": 1, "line_discount": Decimal("0.00")}]
    totals = PricingService.calculate(
        lines,
        {
            "discount_type": "fixed",
            "discount_value": "20.00",
            "discount_applied_amount": "99.00",
        },
    )
    assert totals["general_discount"] == Decimal("20.00")

    try:
        PricingService.calculate(
            lines,
            {"discount_type": "percentage", "discount_value": "101"},
        )
        assert False, "Expected percentage above 100 to be rejected"
    except ValueError:
        pass

    try:
        PricingService.calculate(
            lines,
            {"discount_type": "fixed", "discount_value": "101"},
        )
        assert False, "Expected discount above the available amount to be rejected"
    except ValueError:
        pass


def test_discount_permission_denies_employee_and_allows_authorized_user():
    from services.sales.discount_service import DiscountService

    employee = SimpleNamespace(role="user", permissions_json='["sales"]')
    authorized = SimpleNamespace(role="user", permissions_json='["sales_apply_discounts"]')

    assert DiscountService.can_apply_manual_discounts(employee) is False
    assert DiscountService.sanitize_manual_adjustments(
        {"discount_type": "fixed", "discount_value": "50"},
        user=employee,
    ) == {}
    assert DiscountService.sanitize_manual_adjustments(
        {"discount_type": "fixed", "discount_value": "50"},
        user=authorized,
    )["discount_value"] == "50"


def test_pricing_service_filters_http_discounts_for_unauthorized_request_user(app):
    from flask_login import login_user, logout_user
    from app import Company, User, db

    company = Company(name="Descuentos HTTP", active=True)
    db.session.add(company)
    db.session.flush()
    employee = User(
        username="discount_http_employee",
        email="discount-http@example.test",
        password_hash="test-password-hash",
        role="user",
        active=True,
        company_id=company.id,
        permissions_json='["sales"]',
    )
    db.session.add(employee)
    db.session.commit()

    with app.test_request_context("/api/checkout"):
        login_user(employee)
        try:
            totals = PricingService.calculate(
                [{"price": Decimal("100.00"), "quantity": 1, "line_discount": Decimal("0.00")}],
                {"discount_type": "fixed", "discount_value": "75.00"},
            )
        finally:
            logout_user()

    assert totals["general_discount"] == Decimal("0.00")


def test_inventory_service_ignores_unauthorized_line_discount_override():
    current_user = SimpleNamespace(role="user", company_id=1, permissions_json='["sales"]')
    product = _FakeProduct(1, company_id=1, stock=2, price="100.00", discount="0.00")
    lines = InventoryService.calculate_lines(
        items={"1": 1},
        current_user=current_user,
        fetch_products_func=lambda ids: {1: product},
        discount_overrides={"1": "90.00"},
    )

    assert lines[0]["discount"] == Decimal("0.00")

    authorized = SimpleNamespace(
        role="user",
        company_id=1,
        permissions_json='["sales_apply_discounts"]',
    )
    try:
        InventoryService.calculate_lines(
            items={"1": 1},
            current_user=authorized,
            fetch_products_func=lambda ids: {1: product},
            discount_overrides={"1": "101.00"},
        )
        assert False, "Expected a line discount above gross to be rejected"
    except ValueError as exc:
        assert "supera" in str(exc)


def test_promotion_discount_does_not_stack_with_manual_discount():
    from services.sales.discount_service import DiscountService

    assert DiscountService.prefer_promotion_discount("20.00", "15.00") == (Decimal("20.00"), False)
    assert DiscountService.prefer_promotion_discount("10.00", "15.00") == (Decimal("15.00"), True)


def test_sales_discount_permission_is_persisted_in_company_membership(app):
    from app import Company, CompanyMembership, User, db
    from company_billing import EMPLOYEE_PERMISSIONS
    from stockarmobile.company_memberships import apply_membership_context, get_membership
    from stockarmobile.permissions import can_apply_manual_discounts

    company_a = Company(name="Descuentos A", active=True)
    company_b = Company(name="Descuentos B", active=True)
    db.session.add_all([company_a, company_b])
    db.session.flush()
    employee = User(
        username="discount_permission_employee",
        email="discount-permission@example.test",
        password_hash="test-password-hash",
        role="user",
        active=True,
        company_id=company_a.id,
        permissions_json='["sales"]',
    )
    db.session.add(employee)
    db.session.flush()
    membership_a = get_membership(employee.id, company_a.id)
    assert membership_a is not None
    membership_a.permissions_json = '["sales","sales_apply_discounts"]'
    db.session.add(CompanyMembership(
        user_id=employee.id,
        company_id=company_b.id,
        role="user",
        permissions_json='["sales"]',
        active=True,
        status="active",
    ))
    db.session.commit()

    assert ("sales_apply_discounts", "Aplicar descuentos manuales en ventas") in EMPLOYEE_PERMISSIONS
    apply_membership_context(employee, get_membership(employee.id, company_a.id))
    assert can_apply_manual_discounts(employee) is True
    apply_membership_context(employee, get_membership(employee.id, company_b.id))
    assert can_apply_manual_discounts(employee) is False


def test_totals_calculate_percentage_and_fixed_surcharge_from_structured_values():
    lines = [{"price": Decimal("29498.00"), "quantity": 1, "line_discount": Decimal("0.00")}]

    percentage = PricingService.calculate(
        lines,
        {
            "surcharge_type": "percentage",
            "surcharge_value": "30",
            "surcharge_reason": "Pago con tarjeta",
            "recargo": "8849.40",
        },
    )
    assert percentage["surcharge"] == Decimal("8849.40")
    assert percentage["total"] == Decimal("38347.40")
    assert percentage["surcharge_adjustment"]["reason"] == "Pago con tarjeta"

    fixed = PricingService.calculate(
        lines,
        {"surcharge_type": "fixed", "surcharge_value": "5000", "recargo": "5000"},
    )
    assert fixed["surcharge"] == Decimal("5000.00")
    assert fixed["total"] == Decimal("34498.00")

    discounted = PricingService.calculate(
        lines,
        {
            "discount_type": "percentage",
            "discount_value": "10",
            "surcharge_type": "percentage",
            "surcharge_value": "30",
        },
    )
    assert discounted["general_discount"] == Decimal("2949.80")
    assert discounted["surcharge"] == Decimal("7964.46")
    assert discounted["total"] == Decimal("34512.66")


def test_totals_match_pos_percentage_surcharge_preview_case():
    totals = PricingService.calculate(
        [{"price": Decimal("15999.00"), "quantity": 1, "line_discount": Decimal("0.00")}],
        {"surcharge_type": "percentage", "surcharge_value": "30"},
    )

    assert totals["subtotal"] == Decimal("15999.00")
    assert totals["surcharge"] == Decimal("4799.70")
    assert totals["total"] == Decimal("20798.70")


def test_sale_service_init_signature_stable():
    service = SaleService(
        require_open_cash_session=lambda json_response=False: None,
        calculate_lines=lambda items, lock_for_update=False, discount_overrides=None: [],
        mark_quote_as_converted=lambda checkout_token, sale_id: None,
        cart_key=lambda: "cart_test",
        to_decimal=lambda value: Decimal("0.00"),
    )
    assert hasattr(service, "create_sale_from_items")


def test_inventory_service_reverse_and_apply_stock():
    product_a = _FakeProduct(1, stock=5)
    product_b = _FakeProduct(2, stock=8)
    sale_items = [
        SimpleNamespace(product_id=1, quantity=1.5, product=product_a),
        SimpleNamespace(product_id=2, quantity=2, product=product_b),
    ]
    InventoryService.reverse_stock(sale_items=sale_items, resolve_product_func=lambda item: item.product)
    assert float(product_a.stock) == 6.5
    assert float(product_b.stock) == 10.0

    lines = [
        {"product": product_a, "quantity": Decimal("0.5")},
        {"product": product_b, "quantity": Decimal("1.0")},
    ]
    InventoryService.apply_stock(lines=lines)
    assert float(product_a.stock) == 6.0
    assert float(product_b.stock) == 9.0


def test_audit_service_lifecycle_events():
    calls = []

    def record_audit(**kwargs):
        calls.append(kwargs)

    AuditService.record_update(record_audit, sale_id=10, reason="correccion")
    AuditService.record_cancel(record_audit, sale_id=10, detail="Venta anulada")
    AuditService.record_delete(record_audit, sale_id=10, total_amount=Decimal("100.00"))

    assert calls[0]["action"] == "sale_update"
    assert "correccion" in calls[0]["detail"]
    assert calls[1]["action"] == "sale_cancel"
    assert calls[2]["action"] == "sale_delete"


def test_validation_service_lifecycle_rules():
    try:
        ValidationService.validate_edit_reason("   ")
        assert False, "Expected missing reason error"
    except ValueError as exc:
        assert "motivo" in str(exc)

    try:
        ValidationService.validate_edit_lines([])
        assert False, "Expected missing lines error"
    except ValueError as exc:
        assert "al menos un producto" in str(exc)

    try:
        ValidationService.validate_delete_role("user")
        assert False, "Expected forbidden role"
    except PermissionError:
        assert True

    try:
        ValidationService.validate_cancel_status("anulada")
        assert False, "Expected already cancelled error"
    except ValueError as exc:
        assert "ya se encuentra anulada" in str(exc)

    assert ValidationService.can_hard_delete("borrador") is True
    assert ValidationService.can_hard_delete("confirmada") is False
    try:
        ValidationService.validate_annul_status("confirmada", comprobante_emitido=True)
        assert False, "Expected fiscalized sale protection"
    except ValueError as exc:
        assert "comprobante" in str(exc)


def test_sale_service_update_sale_rejects_cancelled_sale_before_touching_inventory():
    service = SaleService(
        require_open_cash_session=lambda json_response=False: None,
        calculate_lines=lambda items, lock_for_update=False, discount_overrides=None: [],
        mark_quote_as_converted=lambda checkout_token, sale_id: None,
        cart_key=lambda: "cart_test",
        to_decimal=lambda value: Decimal("0.00"),
    )
    service._lock_sale_for_update = lambda sale: sale
    fake_sale = SimpleNamespace(status="anulada", items=[])
    fake_form = SimpleNamespace(getlist=lambda _key: [], get=lambda _key: "")

    try:
        service.update_sale(
            sale=fake_sale,
            form=fake_form,
            reason="corrección de prueba",
            current_open_cash_session=lambda: None,
            sale_snapshot=lambda _sale: (_ for _ in ()).throw(AssertionError("snapshot touched")),
            json_dumps=lambda payload: str(payload),
        )
        assert False, "Expected cancelled sale edit to be rejected"
    except ValueError as exc:
        assert "anulada" in str(exc)


def test_sale_service_update_sale_rejects_missing_reason_early():
    service = SaleService(
        require_open_cash_session=lambda json_response=False: None,
        calculate_lines=lambda items, lock_for_update=False, discount_overrides=None: [],
        mark_quote_as_converted=lambda checkout_token, sale_id: None,
        cart_key=lambda: "cart_test",
        to_decimal=lambda value: Decimal("0.00"),
    )
    fake_sale = SimpleNamespace(items=[])
    fake_form = SimpleNamespace(getlist=lambda _key: [], get=lambda _key: "")

    try:
        service.update_sale(
            sale=fake_sale,
            form=fake_form,
            reason="",
            current_open_cash_session=lambda: None,
            sale_snapshot=lambda _sale: {},
            json_dumps=lambda payload: str(payload),
        )
        assert False, "Expected validation error"
    except ValueError as exc:
        assert "motivo" in str(exc)


def test_sale_service_cancel_sale_and_delete_sale_unit(monkeypatch):
    class _FakeSession:
        def __init__(self):
            self.deleted = []
            self.commits = 0

        def delete(self, row):
            self.deleted.append(row)

        def commit(self):
            self.commits += 1

    class _FakeFilter:
        def __init__(self):
            self.deleted_calls = []

        def delete(self, synchronize_session=False):
            self.deleted_calls.append(synchronize_session)

    class _FakeCashMovement:
        query = SimpleNamespace(filter_by=lambda **kwargs: _FakeFilter())

    session = _FakeSession()
    audit_calls = []

    monkeypatch.setattr(stock_app, "db", SimpleNamespace(session=session))
    monkeypatch.setattr(stock_app, "record_audit", lambda **kwargs: audit_calls.append(kwargs))
    monkeypatch.setattr(stock_app, "CashMovement", _FakeCashMovement)
    monkeypatch.setattr(sale_service_module, "current_user", SimpleNamespace(role="admin"))

    service = SaleService(
        require_open_cash_session=lambda json_response=False: None,
        calculate_lines=lambda items, lock_for_update=False, discount_overrides=None: [],
        mark_quote_as_converted=lambda checkout_token, sale_id: None,
        cart_key=lambda: "cart_test",
        to_decimal=lambda value: Decimal("0.00"),
    )

    service._lock_sale_for_update = lambda sale: sale
    # The unit test isolates inventory/cash mechanics; fiscal-document
    # lifecycle protection is exercised with the real database below.
    service._ensure_fiscal_sale_mutable = lambda sale, *, operation: None

    # This test isolates the sale service's cancellation mechanics; CRM state
    # synchronization is covered separately with a real app/database context.
    monkeypatch.setattr(service, "_sync_crm_opportunity_after_sale_annulment", lambda sale: None)

    sale_cancel = SimpleNamespace(id=7, status="confirmada")
    cancelled = service.cancel_sale(sale=sale_cancel, detail="Anulación de prueba")
    assert cancelled.status == "anulada"

    product = _FakeProduct(1, stock=3)
    item = SimpleNamespace(product_id=1, quantity=2, product=product)
    sale_annul = SimpleNamespace(
        id=8,
        total_amount=Decimal("22.00"),
        status="confirmada",
        comprobante_emitido=False,
        items=[item],
    )
    annulled = service.annul_sale(
        sale=sale_annul,
        resolve_product_for_item=lambda _item: _item.product,
        detail="Anulación de prueba",
    )
    assert annulled.id == 8
    assert annulled.status == "anulada"
    assert float(product.stock) == 5.0
    assert sale_annul not in session.deleted
    assert session.commits >= 2
    assert any(call.get("action") == "sale_cancel" for call in audit_calls)
    
    draft_product = _FakeProduct(2, stock=3)
    draft_item = SimpleNamespace(product_id=2, quantity=1, product=draft_product)
    sale_delete = SimpleNamespace(
        id=9,
        total_amount=Decimal("22.00"),
        status="borrador",
        comprobante_emitido=False,
        items=[draft_item],
    )
    deleted = service.delete_sale(
        sale=sale_delete,
        resolve_product_for_item=lambda _item: _item.product,
    )
    assert deleted.id == 9
    assert float(draft_product.stock) == 4.0
    assert sale_delete in session.deleted
    assert any(call.get("action") == "sale_delete" for call in audit_calls)


def test_arca_authorized_pending_and_unknown_documents_block_sale_mutations(app):
    import pytest
    from app import Company, FiscalConnection, FiscalDocument, Sale, db

    with app.app_context():
        company = Company(name="Fiscal sale mutation guard", active=True)
        db.session.add(company)
        db.session.flush()
        sale = Sale(
            customer="Cliente fiscal",
            company_id=company.id,
            status="confirmada",
            total_amount=121,
        )
        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit="20123456786",
            status="ready",
        )
        db.session.add_all([sale, connection])
        db.session.flush()
        for index, status in enumerate(("authorized", "pending", "unknown"), start=1):
            db.session.add(FiscalDocument(
                company_id=company.id,
                connection_id=connection.id,
                source_type="sale",
                source_id=sale.id,
                idempotency_key=f"sale:{sale.id}:guard:{index}",
                issuer_cuit=connection.issuer_cuit,
                environment=connection.environment,
                cbte_tipo=6,
                pos_number=1,
                cbte_number=index,
                status=status,
                currency_code="PES",
                exchange_rate=1,
                total_amount=121,
                request_fingerprint=f"{index:064d}",
            ))
        db.session.flush()

        for operation in ("edit", "cancel", "annul"):
            with pytest.raises(ValueError, match="ARCA|CAE"):
                SaleService._ensure_fiscal_sale_mutable(sale, operation=operation)
        with pytest.raises(ValueError, match="eliminar físicamente"):
            SaleService._ensure_fiscal_sale_mutable(sale, operation="delete")
        db.session.rollback()


def test_active_arca_preflight_lock_blocks_sale_mutations_before_document_persistence(app):
    import pytest
    from datetime import datetime, timedelta
    from app import Company, FiscalConnection, Sale, db

    with app.app_context():
        company = Company(name="Fiscal preflight lock", active=True)
        db.session.add(company)
        db.session.flush()
        sale = Sale(
            customer="Venta mientras prepara ARCA",
            company_id=company.id,
            status="confirmada",
            total_amount=80,
        )
        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit="20123456786",
            status="ready",
            issuance_lock_key="sale:other:in-preflight",
            issuance_lock_acquired_at=datetime.utcnow() - timedelta(seconds=30),
        )
        db.session.add_all([sale, connection])
        db.session.flush()

        with pytest.raises(ValueError, match="preparando una emisión fiscal ARCA"):
            SaleService._ensure_fiscal_sale_mutable(sale, operation="edit")
        connection.issuance_lock_acquired_at = datetime.utcnow() - timedelta(minutes=11)
        db.session.flush()
        with pytest.raises(ValueError, match="preparando una emisión fiscal ARCA"):
            SaleService._ensure_fiscal_sale_mutable(sale, operation="edit")
        db.session.rollback()


def test_rejected_arca_document_allows_sale_correction_but_preserves_audit_link(app):
    import pytest
    from app import Company, FiscalConnection, FiscalDocument, Sale, db

    with app.app_context():
        company = Company(name="Fiscal rejected sale guard", active=True)
        db.session.add(company)
        db.session.flush()
        sale = Sale(
            customer="Cliente fiscal rechazado",
            company_id=company.id,
            status="confirmada",
            total_amount=121,
        )
        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit="20123456786",
            status="ready",
        )
        db.session.add_all([sale, connection])
        db.session.flush()
        db.session.add(FiscalDocument(
            company_id=company.id,
            connection_id=connection.id,
            source_type="sale",
            source_id=sale.id,
            idempotency_key=f"sale:{sale.id}:rejected",
            issuer_cuit=connection.issuer_cuit,
            environment=connection.environment,
            cbte_tipo=6,
            pos_number=1,
            cbte_number=1,
            status="rejected",
            currency_code="PES",
            exchange_rate=1,
            total_amount=121,
            request_fingerprint="r" * 64,
        ))
        db.session.flush()

        for operation in ("edit", "cancel", "annul"):
            SaleService._ensure_fiscal_sale_mutable(sale, operation=operation)
        with pytest.raises(ValueError, match="eliminar físicamente"):
            SaleService._ensure_fiscal_sale_mutable(sale, operation="delete")
        db.session.rollback()

def test_sale_lifecycle_lock_refreshes_authoritative_sale_state_and_items(app):
    from sqlalchemy import update
    from flask_login import login_user
    from app import Company, Product, Sale, SaleItem, User, db

    with app.app_context():
        company = Company(name="Sale lifecycle lock", active=True)
        db.session.add(company)
        db.session.flush()
        product = Product(
            barcode="SALE-LOCK-001",
            name="Producto de prueba",
            price=10,
            cost_price=5,
            stock=5,
            active=True,
            company_id=company.id,
        )
        sale = Sale(
            customer="Cliente de prueba",
            company_id=company.id,
            status="confirmada",
            total_amount=10,
        )
        user = User(
            username="sale-lock-admin",
            email="sale-lock-admin@example.test",
            password_hash="test-hash",
            role="admin",
            active=True,
            company_id=company.id,
        )
        db.session.add_all([product, sale, user])
        db.session.flush()
        item = SaleItem(
            sale_id=sale.id,
            product_id=product.id,
            quantity=1,
            price=10,
        )
        db.session.add(item)
        db.session.commit()

        stale_sale = Sale.query.filter_by(id=sale.id).first()
        assert stale_sale.status == "confirmada"
        assert stale_sale.items[0].quantity == 1

        # Simulate a concurrent SQL update after this session initially
        # loaded the row and its collection, leaving the ORM identity stale.
        db.session.execute(
            update(Sale)
            .where(Sale.id == sale.id)
            .values(status="anulada")
            .execution_options(synchronize_session=False)
        )
        db.session.execute(
            update(SaleItem)
            .where(SaleItem.id == item.id)
            .values(quantity=3)
            .execution_options(synchronize_session=False)
        )
        assert stale_sale.status == "confirmada"
        assert stale_sale.items[0].quantity == 1

        service = SaleService(
            require_open_cash_session=lambda json_response=False: None,
            calculate_lines=lambda items, lock_for_update=False, discount_overrides=None: [],
            mark_quote_as_converted=lambda checkout_token, sale_id: None,
            cart_key=lambda: "cart_test",
            to_decimal=lambda value: Decimal("0.00"),
        )
        with app.test_request_context("/"):
            login_user(user)
            locked_sale = service._lock_sale_for_update(stale_sale)

        assert locked_sale.status == "anulada"
        assert len(locked_sale.items) == 1
        assert locked_sale.items[0].quantity == 3


def test_legacy_stock_reversal_locks_and_refreshes_product_before_increment(app):
    from sqlalchemy import update
    from app import Company, Product, db

    with app.app_context():
        company = Company(name="Legacy stock lock", active=True)
        db.session.add(company)
        db.session.flush()
        product = Product(
            barcode="SALE-STOCK-LOCK-001",
            name="Producto legado",
            price=10,
            cost_price=5,
            stock=5,
            active=True,
            company_id=company.id,
        )
        db.session.add(product)
        db.session.commit()

        stale_product = Product.query.filter_by(id=product.id).first()
        assert stale_product.stock == 5

        # Simulate a SQL stock update after the ORM object was first read.
        # The reversal must increment the persisted value (3),
        # not overwrite it with the stale value (5) plus the returned quantity.
        db.session.execute(
            update(Product)
            .where(Product.id == product.id)
            .values(stock=3)
            .execution_options(synchronize_session=False)
        )
        assert stale_product.stock == 5

        item = SimpleNamespace(
            product_id=product.id,
            quantity=2,
            product=stale_product,
        )
        InventoryService.reverse_stock(
            sale_items=[item],
            resolve_product_func=lambda row: row.product,
        )

        assert stale_product.stock == 5


def test_branch_stock_lock_refreshes_cached_row_after_another_stock_commit(app):
    from sqlalchemy import update
    from app import Branch, BranchStock, Company, Product, db
    from stockarmobile.branch_inventory import get_branch_stock

    with app.app_context():
        company = Company(name="Branch stock refresh", active=True)
        db.session.add(company)
        db.session.flush()
        branch = Branch(
            company_id=company.id,
            name="Sucursal principal",
            code="MAIN",
            active=True,
            is_default=True,
        )
        product = Product(
            barcode="BRANCH-STOCK-REFRESH-001",
            name="Producto por sucursal",
            price=10,
            cost_price=5,
            stock=5,
            active=True,
            company_id=company.id,
        )
        db.session.add_all([branch, product])
        db.session.flush()
        stock = BranchStock(
            company_id=company.id,
            branch_id=branch.id,
            product_id=product.id,
            stock=5,
            min_stock=0,
            reserved_stock=0,
        )
        db.session.add(stock)
        db.session.commit()

        cached_product = Product.query.filter_by(id=product.id).first()
        cached_stock = get_branch_stock(cached_product, branch.id)
        assert cached_stock.stock == 5

        db.session.execute(
            update(BranchStock)
            .where(BranchStock.id == cached_stock.id)
            .values(stock=2)
            .execution_options(synchronize_session=False)
        )
        assert cached_stock.stock == 5

        locked_stock = get_branch_stock(cached_product, branch.id, lock=True)
        assert locked_stock.stock == 2


def test_sale_edit_product_lock_set_is_sorted_scoped_and_refreshed(app):
    from flask_login import login_user
    from sqlalchemy import update
    from app import Company, Product, User, db

    with app.app_context():
        company = Company(name="Sale edit product lock", active=True)
        other_company = Company(name="Other sale edit tenant", active=True)
        db.session.add_all([company, other_company])
        db.session.flush()
        first = Product(
            barcode="SALE-EDIT-LOCK-001", name="Producto 1", price=10,
            cost_price=5, stock=10, active=True, company_id=company.id,
        )
        second = Product(
            barcode="SALE-EDIT-LOCK-002", name="Producto 2", price=20,
            cost_price=10, stock=20, active=True, company_id=company.id,
        )
        foreign = Product(
            barcode="SALE-EDIT-LOCK-003", name="Producto ajeno", price=30,
            cost_price=15, stock=30, active=True, company_id=other_company.id,
        )
        user = User(
            username="sale-edit-lock-admin",
            email="sale-edit-lock-admin@example.test",
            password_hash="test-hash",
            role="admin",
            active=True,
            company_id=company.id,
        )
        db.session.add_all([first, second, foreign, user])
        db.session.commit()

        first_id, second_id, foreign_id = first.id, second.id, foreign.id
        stale_second = db.session.get(Product, second_id)
        assert stale_second.stock == 20
        db.session.execute(
            update(Product)
            .where(Product.id == second_id)
            .values(stock=7)
            .execution_options(synchronize_session=False)
        )
        assert stale_second.stock == 20

        service = SaleService(
            require_open_cash_session=lambda json_response=False: None,
            calculate_lines=lambda items, lock_for_update=False, discount_overrides=None: [],
            mark_quote_as_converted=lambda checkout_token, sale_id: None,
            cart_key=lambda: "cart_test",
            to_decimal=lambda value: Decimal("0.00"),
        )
        with app.test_request_context("/"):
            login_user(user)
            locked = service._lock_products_for_sale_update(
                [second_id, foreign_id, first_id, second_id]
            )

        assert list(locked) == [first_id, second_id]
        assert locked[second_id].stock == 7
        assert foreign_id not in locked

def test_sale_checkout_idempotent_retry_succeeds_without_open_cash_session(app):
    from flask_login import login_user
    from app import Company, Sale, User, db

    with app.app_context():
        company = Company(name="Sale checkout idempotency", active=True)
        db.session.add(company)
        db.session.flush()
        user = User(
            username="sale-checkout-idempotency",
            email="sale-checkout-idempotency@example.test",
            password_hash="test-hash",
            role="admin",
            active=True,
            company_id=company.id,
        )
        db.session.add(user)
        db.session.flush()
        sale = Sale(
            customer="Cliente existente",
            company_id=company.id,
            seller_id=user.id,
            client_txn_id="checkout-retry-closed-cash",
            status="confirmada",
            total_amount=100,
        )
        db.session.add(sale)
        db.session.commit()
        sale_id = sale.id

        def unexpected_cash_lookup(*, json_response=False):
            raise AssertionError("An idempotent replay must not require an open cash session.")

        service = SaleService(
            require_open_cash_session=unexpected_cash_lookup,
            calculate_lines=lambda items, lock_for_update=False, discount_overrides=None, branch_id=None: [],
            mark_quote_as_converted=lambda checkout_token, sale_id: None,
            cart_key=lambda: "cart_test",
            to_decimal=lambda value: Decimal("0.00"),
        )
        with app.test_request_context("/"):
            login_user(user)
            response = service.create_sale_from_items(
                items={},
                data={"checkout_token": "checkout-retry-closed-cash"},
                json_response=True,
            )

        assert response.get_json()["sale_id"] == sale_id

def test_stock_reversal_fails_closed_when_product_cannot_be_resolved():
    import pytest

    item = SimpleNamespace(product_id=99, quantity=2, product=None)
    with pytest.raises(ValueError, match="(?i)no se pudo resolver un producto"):
        InventoryService.reverse_stock(
            sale_items=[item],
            resolve_product_func=lambda _item: None,
        )


def test_converted_quote_retry_does_not_bypass_seller_authorization(app):
    from flask_login import login_user
    from app import Company, Quote, Sale, User, db

    with app.app_context():
        company = Company(name="Quote retry authorization", active=True)
        db.session.add(company)
        db.session.flush()
        owner = User(
            username="quote-owner",
            email="quote-owner@example.test",
            password_hash="test-hash",
            role="user",
            active=True,
            company_id=company.id,
        )
        other_seller = User(
            username="quote-other-seller",
            email="quote-other-seller@example.test",
            password_hash="test-hash",
            role="user",
            active=True,
            company_id=company.id,
        )
        db.session.add_all([owner, other_seller])
        db.session.flush()
        sale = Sale(
            customer="Cliente del propietario",
            company_id=company.id,
            seller_id=owner.id,
            client_txn_id="quote-cart-placeholder",
            status="confirmada",
            total_amount=100,
        )
        db.session.add(sale)
        db.session.flush()
        quote = Quote(
            company_id=company.id,
            created_by_user_id=owner.id,
            seller_id=owner.id,
            number="Q-RETRY-AUTH-001",
            status="CONVERTIDO",
            converted_sale_id=sale.id,
            total_amount=100,
        )
        db.session.add(quote)
        db.session.commit()

        cash_lookups = []
        def unexpected_cash_lookup(*, json_response=False):
            cash_lookups.append(True)
            raise AssertionError("Unauthorized quote retries must be rejected before cash validation.")

        service = SaleService(
            require_open_cash_session=unexpected_cash_lookup,
            calculate_lines=lambda items, lock_for_update=False, discount_overrides=None, branch_id=None: [],
            mark_quote_as_converted=lambda checkout_token, sale_id: None,
            cart_key=lambda: "cart_test",
            to_decimal=lambda value: Decimal("0.00"),
        )
        with app.test_request_context("/"):
            login_user(other_seller)
            response, status = service.create_sale_from_items(
                items={},
                data={"quote_id": quote.id, "checkout_token": f"quote-cart-{quote.id}"},
                json_response=True,
            )

        assert status == 400
        assert "No tenés permiso" in response.get_json()["error"]
        assert "sale_id" not in response.get_json()
        assert cash_lookups == []

