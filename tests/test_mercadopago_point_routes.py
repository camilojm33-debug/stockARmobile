def test_point_routes_are_registered_without_replacing_legacy_qr_routes(app):
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    assert "/admin/mercado-pago/callback" in rules
    assert "/admin/mercado-pago/terminals" in rules
    assert "/admin/mercado-pago/webhook" in rules
    assert "/ventas/api/mp-point/create" in rules
    assert "/ventas/api/mp-point/status" in rules
    assert "/ventas/api/mp-point/recover" in rules
    assert "/ventas/api/mp-point/cancel" in rules
    assert "/ventas/api/mp-point/finalize" in rules
    assert "/ventas/api/mp-qr/create" in rules
    assert "/ventas/api/mp-qr/finalize" in rules


def test_point_webhook_ignores_other_mercado_pago_event_types(app):
    response = app.test_client().post(
        "/admin/mercado-pago/webhook",
        json={"type": "payment", "data": {"id": "123"}},
    )
    assert response.status_code == 200
    assert response.get_json() == {"received": True, "ignored": True}


def test_point_webhook_rejects_invalid_signature_before_database_lookup(app, monkeypatch):
    from services.mercadopago_point_service import MercadoPagoPointService

    monkeypatch.setattr(
        MercadoPagoPointService,
        "validate_webhook_signature",
        lambda self, **kwargs: False,
    )
    response = app.test_client().post(
        "/admin/mercado-pago/webhook?data.id=ORD-POINT-1",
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
        "webhook",
        lambda: (jsonify({"received": True, "point_dispatch": True}), 200),
    )
    response = app.test_client().post(
        "/admin/webhooks/mercadopago",
        json={"type": "order", "data": {"id": "ORD-POINT-2"}},
    )
    assert response.status_code == 200
    assert response.get_json()["point_dispatch"] is True
