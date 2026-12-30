def test_point_routes_are_registered_without_replacing_legacy_qr_routes(app):
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/admin/mercado-pago/callback" in rules
    assert "/admin/mercado-pago/terminals" in rules
    assert "/admin/mercado-pago/terminals/configure-pdv" in rules
    assert "/admin/webhooks/mercadopago" in rules
    assert "/ventas/api/mp-point/create" in rules
    assert "/ventas/api/mp-point/status" in rules
    assert "/ventas/api/mp-point/recover" in rules
    assert "/ventas/api/mp-point/cancel" in rules
    assert "/ventas/api/mp-point/finalize" in rules
    assert "/ventas/api/mp-qr/create" in rules
    assert "/ventas/api/mp-qr/finalize" in rules


def test_point_webhook_rejects_invalid_signature_before_database_lookup(app, monkeypatch):
    from services.mercadopago_point_service import MercadoPagoPointService

    monkeypatch.setattr(
        MercadoPagoPointService,
        "validate_webhook_signature",
        lambda **kwargs: False,
    )
    response = app.test_client().post(
        "/admin/webhooks/mercadopago?data.id=ORD-POINT-1",
        json={"type": "order", "data": {"id": "ORD-POINT-1"}},
        headers={"x-request-id": "request-1", "x-signature": "ts=1,v1=invalid"},
    )
    assert response.status_code == 401
    assert "Firma" in response.get_json()["error"]



def test_existing_billing_webhook_dispatches_only_order_events_to_point(app, monkeypatch):
    from flask import jsonify
    import mercadopago_point

    monkeypatch.setattr(
        mercadopago_point,
        "process_point_order_webhook",
        lambda: (jsonify({"received": True, "point_dispatch": True}), 200),
    )
    response = app.test_client().post(
        "/admin/webhooks/mercadopago",
        json={"type": "order", "data": {"id": "ORD-POINT-2"}},
    )
    assert response.status_code == 200
    assert response.get_json()["point_dispatch"] is True



def test_existing_webhook_records_only_verified_point_order_and_is_idempotent(app, monkeypatch):
    import json
    from decimal import Decimal

    from app import Company, MercadoPagoConnection, Payment, User, db
    from services.mercadopago_oauth_service import MercadoPagoOAuthService
    from services.mercadopago_point_service import MercadoPagoPointService

    company = Company(name="Point Webhook QA", active=True)
    db.session.add(company)
    db.session.flush()
    user = User(
        username="point-webhook-admin",
        email="point-webhook-admin@example.test",
        company_id=company.id,
        role="admin",
        active=True,
    )
    user.set_password("Test-password-123!")
    db.session.add(user)
    connection = MercadoPagoConnection(
        company_id=company.id,
        mp_user_id="MP-USER-123",
        status="connected",
        metadata_json="{}",
    )
    db.session.add(connection)
    order_id = "ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D"
    external_reference = "point_0123456789abcdef0123456789abcdef0123456789abcdef"
    payment = Payment(
        payment_id="point_req_webhook_test_123",
        external_reference=external_reference,
        company_id=company.id,
        user_id=user.id,
        amount=Decimal("125.00"),
        currency="ARS",
        status="pending",
        payment_method="Mercado Pago Point",
        provider="mercadopago_point",
        reference=order_id,
        payload_json=json.dumps({
            "flow": "point_pdv",
            "immutable": {
                "terminal_id": "NEWLAND_N950__SERIAL123",
                "amount": "125.00",
                "currency": "ARS",
            },
            "provider_order": {"id": order_id},
        }),
    )
    db.session.add(payment)
    db.session.commit()

    order = {
        "id": order_id,
        "type": "point",
        "user_id": "MP-USER-123",
        "external_reference": external_reference,
        "currency": "ARS",
        "status": "processed",
        "last_updated_date": "2026-12-27T23:00:00.000-03:00",
        "config": {"point": {"terminal_id": "NEWLAND_N950__SERIAL123"}},
        "transactions": {
            "payments": [{
                "id": "PAY-POINT-123",
                "amount": "125.00",
                "status": "processed",
                "status_detail": "accredited",
            }]
        },
    }
    monkeypatch.setattr(MercadoPagoPointService, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(MercadoPagoOAuthService, "ensure_access_token", lambda self, company_id: "merchant-token")
    monkeypatch.setattr(MercadoPagoPointService, "get_order", lambda self, access_token, order_id: order)

    client = app.test_client()
    request_data = {
        "type": "order",
        "action": "order.processed",
        "date_created": "2026-12-27T23:00:00.000-03:00",
        "data": {"id": order_id, "external_reference": external_reference},
    }
    headers = {"x-request-id": "point-request-123", "x-signature": "ts=1798423200,v1=test"}
    first = client.post(
        f"/admin/webhooks/mercadopago?data.id={order_id}",
        json=request_data,
        headers=headers,
    )
    assert first.status_code == 200
    assert first.get_json()["status"] == "approved"
    db.session.refresh(payment)
    assert payment.status == "approved"
    assert payment.paid_at is not None
    assert payment.reference == order_id

    second = client.post(
        f"/admin/webhooks/mercadopago?data.id={order_id}",
        json=request_data,
        headers=headers,
    )
    assert second.status_code == 200
    assert second.get_json()["duplicate"] is True



def test_point_account_and_terminal_management_requires_company_pin(app, monkeypatch):
    import company_billing
    import mercadopago_point

    monkeypatch.setattr(mercadopago_point, "_company_id", lambda: 123)
    monkeypatch.setattr(company_billing, "_is_pin_verified", lambda company_id: False)

    with app.test_request_context("/admin/mercado-pago/"):
        response = mercadopago_point._require_company_pin()
        assert response.status_code == 302
        assert response.location.endswith("/admin/company-settings?panel=mercado-pago")

    monkeypatch.setattr(company_billing, "_is_pin_verified", lambda company_id: int(company_id) == 123)
    with app.test_request_context("/admin/mercado-pago/"):
        assert mercadopago_point._require_company_pin() is None

def test_point_oauth_requests_all_required_scopes_by_default(app, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    monkeypatch.setenv("MP_CLIENT_ID", "test-client-id")
    monkeypatch.delenv("MP_OAUTH_SCOPE", raising=False)

    authorization_url = MercadoPagoOAuthService().build_authorization_url(
        state="state-test",
        redirect_uri="https://example.test/admin/mercado-pago/callback",
    )
    scope = parse_qs(urlparse(authorization_url).query)["scope"][0]

    assert set(scope.split()) == {"offline_access", "read", "write"}


def test_point_oauth_custom_scope_cannot_remove_required_point_permissions(app, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    monkeypatch.setenv("MP_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("MP_OAUTH_SCOPE", "read")

    authorization_url = MercadoPagoOAuthService().build_authorization_url(
        state="state-test",
        redirect_uri="https://example.test/admin/mercado-pago/callback",
    )
    scope = parse_qs(urlparse(authorization_url).query)["scope"][0]

    assert set(scope.split()) == {"offline_access", "read", "write"}
