import json
from decimal import Decimal

import pytest

from app import Company, Payment, User, db
from services.mercadopago_point_ledger_service import (
    MercadoPagoPointLedgerError,
    MercadoPagoPointLedgerService,
)


@pytest.fixture
def point_ledger_tenant(app):
    company = Company(name="Point Ledger QA", active=True)
    db.session.add(company)
    db.session.flush()
    user = User(
        username="point-ledger-admin",
        email="point-ledger-admin@example.test",
        company_id=company.id,
        role="admin",
        active=True,
    )
    user.set_password("Test-password-123!")
    db.session.add(user)
    db.session.commit()
    return company, user


def test_reserve_creates_durable_tenant_payment(point_ledger_tenant):
    company, user = point_ledger_tenant
    row, result = MercadoPagoPointLedgerService.reserve(
        company_id=company.id,
        user_id=user.id,
        amount=Decimal("1250.00"),
        terminal_id="NEWLAND_N950__SERIAL1",
        idempotency_key="checkout-uuid-1",
        branch_id=7,
        cash_session_id=11,
        sale_snapshot={"cart_hash": "abc123"},
    )
    assert result == "reserved"
    assert row.provider == "mercadopago_point"
    assert row.status == "processing"
    assert row.company_id == company.id
    assert row.amount == Decimal("1250.00")
    payload = json.loads(row.payload_json)
    assert payload["flow"] == "point_pdv"
    assert payload["immutable"]["branch_id"] == 7


def test_reserve_reuses_same_key_and_same_payload(point_ledger_tenant):
    company, user = point_ledger_tenant
    args = dict(
        company_id=company.id,
        user_id=user.id,
        amount="1250.00",
        terminal_id="NEWLAND_N950__SERIAL1",
        idempotency_key="checkout-uuid-2",
    )
    first, result = MercadoPagoPointLedgerService.reserve(**args)
    assert result == "reserved"
    with pytest.raises(MercadoPagoPointLedgerError, match="todavía no conciliado"):
        MercadoPagoPointLedgerService.reserve(**args)
    assert Payment.query.filter_by(company_id=company.id, provider="mercadopago_point").count() == 1


def test_reserve_rejects_same_key_with_changed_amount(point_ledger_tenant):
    company, user = point_ledger_tenant
    base = dict(
        company_id=company.id,
        user_id=user.id,
        terminal_id="NEWLAND_N950__SERIAL1",
        idempotency_key="checkout-uuid-3",
    )
    MercadoPagoPointLedgerService.reserve(amount="100.00", **base)
    with pytest.raises(MercadoPagoPointLedgerError, match="otros datos"):
        MercadoPagoPointLedgerService.reserve(amount="101.00", **base)


def test_mark_order_created_persists_remote_order_id(point_ledger_tenant):
    company, user = point_ledger_tenant
    row, _ = MercadoPagoPointLedgerService.reserve(
        company_id=company.id,
        user_id=user.id,
        amount="500.00",
        terminal_id="NEWLAND_N950__SERIAL1",
        idempotency_key="checkout-uuid-4",
    )
    updated = MercadoPagoPointLedgerService.mark_order_created(
        payment_id=row.payment_id,
        company_id=company.id,
        order={"id": "ORD-POINT-123", "status": "created"},
    )
    assert updated.reference == "ORD-POINT-123"
    assert updated.status == "pending"


def test_uncertain_attempt_blocks_second_order(point_ledger_tenant):
    company, user = point_ledger_tenant
    args = dict(
        company_id=company.id,
        user_id=user.id,
        amount="500.00",
        terminal_id="NEWLAND_N950__SERIAL1",
        idempotency_key="checkout-uuid-5",
    )
    row, _ = MercadoPagoPointLedgerService.reserve(**args)
    MercadoPagoPointLedgerService.mark_uncertain(
        payment_id=row.payment_id,
        company_id=company.id,
        reason="timeout",
    )
    with pytest.raises(MercadoPagoPointLedgerError, match="No se enviará otra orden"):
        MercadoPagoPointLedgerService.reserve(**args)



def test_idempotency_scope_includes_company_and_seller_user(point_ledger_tenant):
    company, first_user = point_ledger_tenant
    second_user = User(
        username="point-ledger-admin-2",
        email="point-ledger-admin-2@example.test",
        company_id=company.id,
        role="admin",
        active=True,
    )
    second_user.set_password("Test-password-123!")
    db.session.add(second_user)
    db.session.commit()

    common = dict(
        company_id=company.id,
        amount="200.00",
        terminal_id="NEWLAND_N950__SERIAL1",
        idempotency_key="same-browser-key",
    )
    first, _ = MercadoPagoPointLedgerService.reserve(user_id=first_user.id, **common)
    second, _ = MercadoPagoPointLedgerService.reserve(user_id=second_user.id, **common)
    assert first.payment_id != second.payment_id
    assert first.user_id == first_user.id
    assert second.user_id == second_user.id



def test_late_create_response_does_not_downgrade_action_required(point_ledger_tenant):
    company, user = point_ledger_tenant
    payment, _ = MercadoPagoPointLedgerService.reserve(
        company_id=company.id,
        user_id=user.id,
        amount="200.00",
        terminal_id="NEWLAND_N950__SERIAL123",
        idempotency_key="action-required-race",
    )
    payment.status = "action_required"
    db.session.commit()

    MercadoPagoPointLedgerService.mark_order_created(
        payment_id=payment.payment_id,
        company_id=company.id,
        order={"id": "ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D", "status": "action_required"},
    )
    db.session.refresh(payment)
    assert payment.status == "action_required"
