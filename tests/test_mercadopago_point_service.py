from decimal import Decimal

import pytest
import requests

from services.mercadopago_point_service import (
    MercadoPagoPointError,
    MercadoPagoPointService,
)


class FakeResponse:
    def __init__(self, status_code=201, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.content = b"{}" if payload is not None else b""

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse(payload={"id": "ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D", "status": "created"})
        self.error = error
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error
        return self.response


def test_list_terminals_uses_merchant_token_and_paging():
    session = FakeSession(FakeResponse(200, {"data": {"terminals": []}}))
    result = MercadoPagoPointService(session=session).list_terminals(
        access_token="merchant-token", limit=500, offset=-2, store_id="store-1"
    )
    args, kwargs = session.calls[0]
    assert result["data"]["terminals"] == []
    assert args[0] == "GET"
    assert args[1].endswith("/terminals/v1/list")
    assert kwargs["headers"]["Authorization"] == "Bearer merchant-token"
    assert kwargs["params"] == {"limit": 50, "offset": 0, "store_id": "store-1"}


def test_create_order_uses_orders_api_amount_reference_and_idempotency():
    session = FakeSession()
    result = MercadoPagoPointService(session=session).create_order(
        access_token="merchant-token",
        terminal_id="NEWLAND_N950__SERIAL123",
        amount=Decimal("1250"),
        external_reference="sale_123",
        description="Venta StockArMobile",
        idempotency_key="point-order-sale-123",
    )
    _args, kwargs = session.calls[0]
    assert result["id"] == "ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D"
    assert kwargs["headers"]["X-Idempotency-Key"] == "point-order-sale-123"
    assert kwargs["json"]["type"] == "point"
    assert kwargs["json"]["external_reference"] == "sale_123"
    assert kwargs["json"]["transactions"]["payments"] == [{"amount": "1250.00"}]
    assert kwargs["json"]["config"]["point"]["terminal_id"] == "NEWLAND_N950__SERIAL123"


@pytest.mark.parametrize("amount", [0, -1, "not-money"])
def test_create_order_rejects_invalid_amount_before_network(amount):
    session = FakeSession()
    with pytest.raises(ValueError):
        MercadoPagoPointService(session=session).create_order(
            access_token="token",
            terminal_id="NEWLAND_N950__SERIAL123",
            amount=amount,
            external_reference="sale_123",
            description="Venta",
            idempotency_key="key-1",
        )
    assert session.calls == []


@pytest.mark.parametrize("reference", ["contains space", "pii@example.com", "a" * 65, "bad/slash"])
def test_create_order_rejects_invalid_external_reference(reference):
    session = FakeSession()
    with pytest.raises(ValueError):
        MercadoPagoPointService(session=session).create_order(
            access_token="token",
            terminal_id="NEWLAND_N950__SERIAL123",
            amount="10.00",
            external_reference=reference,
            description="Venta",
            idempotency_key="key-1",
        )
    assert session.calls == []


def test_create_order_rejects_bad_expiration():
    session = FakeSession()
    with pytest.raises(ValueError):
        MercadoPagoPointService(session=session).create_order(
            access_token="token",
            terminal_id="NEWLAND_N950__SERIAL123",
            amount="10.00",
            external_reference="sale_123",
            description="Venta",
            idempotency_key="key-1",
            expiration_seconds=10,
        )
    assert session.calls == []


def test_create_order_rejects_missing_terminal_and_token():
    service = MercadoPagoPointService(session=FakeSession())
    with pytest.raises(ValueError):
        service.create_order(
            access_token="token",
            terminal_id="",
            amount="10",
            external_reference="sale_1",
            description="Venta",
            idempotency_key="key",
        )
    with pytest.raises(ValueError):
        service.list_terminals(access_token="")


def test_request_error_marks_result_as_uncertain_and_does_not_retry():
    session = FakeSession(error=requests.Timeout("timeout"))
    service = MercadoPagoPointService(session=session)
    with pytest.raises(MercadoPagoPointError, match="incierto") as exc_info:
        service.create_order(
            access_token="token",
            terminal_id="NEWLAND_N950__SERIAL123",
            amount="10",
            external_reference="sale_1",
            description="Venta",
            idempotency_key="stable-key",
        )
    assert len(session.calls) == 1
    assert exc_info.value.uncertain is True


def test_provider_error_is_reported_without_token():
    session = FakeSession(FakeResponse(401, {"message": "invalid access token", "error": "unauthorized"}))
    with pytest.raises(MercadoPagoPointError) as exc_info:
        MercadoPagoPointService(session=session).list_terminals(access_token="secret-token")
    assert exc_info.value.status_code == 401
    assert exc_info.value.error_code == "unauthorized"
    assert "secret-token" not in str(exc_info.value)
    assert exc_info.value.uncertain is False



def test_full_refund_uses_empty_body_and_idempotency_key():
    session = FakeSession(FakeResponse(201, {"id": "ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D", "status": "refunded"}))
    result = MercadoPagoPointService(session=session).refund_order(
        access_token="merchant-token",
        order_id="ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D",
        idempotency_key="point-refund-full-1",
    )
    _args, kwargs = session.calls[0]
    assert result["status"] == "refunded"
    assert kwargs["json"] is None
    assert kwargs["headers"]["X-Idempotency-Key"] == "point-refund-full-1"


def test_partial_refund_requires_payment_transaction_id_and_sends_amount():
    session = FakeSession(FakeResponse(201, {"id": "ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D", "status": "processed"}))
    result = MercadoPagoPointService(session=session).refund_order(
        access_token="merchant-token",
        order_id="ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D",
        idempotency_key="point-refund-partial-1",
        transaction_id="PAY-1",
        amount=Decimal("25.50"),
    )
    _args, kwargs = session.calls[0]
    assert result["status"] == "processed"
    assert kwargs["json"] == {"transactions": [{"id": "PAY-1", "amount": "25.50"}]}


def test_partial_refund_without_transaction_id_is_rejected_before_network():
    session = FakeSession()
    with pytest.raises(ValueError):
        MercadoPagoPointService(session=session).refund_order(
            access_token="merchant-token",
            order_id="ORD01JYH1Z1YJN4HZ8J3Q0RB3YP6D",
            idempotency_key="point-refund-partial-2",
            amount="10.00",
        )
    assert session.calls == []



def test_list_all_terminals_collects_all_pages():
    class PagedSession:
        def __init__(self):
            self.calls = []
            self.pages = [
                FakeResponse(200, {"data": {"terminals": [{"id": "T1"}]}, "paging": {"total": 2, "offset": 0, "limit": 1}}),
                FakeResponse(200, {"data": {"terminals": [{"id": "T2"}]}, "paging": {"total": 2, "offset": 1, "limit": 1}}),
            ]

        def request(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return self.pages.pop(0)

    session = PagedSession()
    result = MercadoPagoPointService(session=session).list_all_terminals(access_token="token")
    assert [row["id"] for row in result["data"]["terminals"]] == ["T1", "T2"]
    assert [call[1]["params"]["offset"] for call in session.calls] == [0, 1]



def test_point_webhook_signature_validates_manifest_and_timestamp():
    import hashlib
    import hmac

    secret = "point-webhook-secret"
    request_id = "request-123"
    data_id = "ORD-POINT-1"
    timestamp = "1700000000"
    manifest = f"id:{data_id};request-id:{request_id};ts:{timestamp};"
    digest = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    signature = f"ts={timestamp},v1={digest}"
    assert MercadoPagoPointService.validate_webhook_signature(
        secret=secret,
        request_id=request_id,
        x_signature=signature,
        data_id=data_id,
        now=1700000000,
    )


def test_point_webhook_signature_rejects_stale_or_missing_secret():
    signature = "ts=1700000000,v1=invalid"
    assert not MercadoPagoPointService.validate_webhook_signature(
        secret="point-webhook-secret",
        request_id="request-123",
        x_signature=signature,
        data_id="ORD-POINT-1",
        now=1700001000,
        max_age_seconds=300,
    )
    assert not MercadoPagoPointService.validate_webhook_signature(
        secret="",
        request_id="request-123",
        x_signature=signature,
        data_id="ORD-POINT-1",
        now=1700000000,
    )



def test_server_error_is_marked_uncertain_but_client_error_is_deterministic():
    server = FakeSession(FakeResponse(503, {"message": "temporary error"}))
    with pytest.raises(MercadoPagoPointError) as server_error:
        MercadoPagoPointService(session=server).list_terminals(access_token="token")
    assert server_error.value.uncertain is True

    client = FakeSession(FakeResponse(400, {"message": "invalid terminal"}))
    with pytest.raises(MercadoPagoPointError) as client_error:
        MercadoPagoPointService(session=client).list_terminals(access_token="token")
    assert client_error.value.uncertain is False



def test_set_terminal_operating_mode_uses_mercado_pago_setup_patch():
    session = FakeSession(FakeResponse(200, {
        "terminals": [{
            "id": "NEWLAND_N950__SERIAL123",
            "operating_mode": "PDV",
        }]
    }))
    result = MercadoPagoPointService(session=session).set_terminal_operating_mode(
        access_token="merchant-token",
        terminal_id="NEWLAND_N950__SERIAL123",
        operating_mode="PDV",
    )
    args, kwargs = session.calls[0]
    assert args[0] == "PATCH"
    assert args[1].endswith("/terminals/v1/setup")
    assert kwargs["headers"]["Authorization"] == "Bearer merchant-token"
    assert kwargs["json"] == {
        "terminals": [{
            "id": "NEWLAND_N950__SERIAL123",
            "operating_mode": "PDV",
        }]
    }
    assert result["terminals"][0]["operating_mode"] == "PDV"


@pytest.mark.parametrize("mode", ["STANDALONE", "INVALID", "", None])
def test_set_terminal_operating_mode_rejects_unsupported_modes_before_network(mode):
    session = FakeSession()
    with pytest.raises(ValueError, match="PDV o SELF_SERVICE"):
        MercadoPagoPointService(session=session).set_terminal_operating_mode(
            access_token="merchant-token",
            terminal_id="NEWLAND_N950__SERIAL123",
            operating_mode=mode,
        )
    assert session.calls == []


def test_set_terminal_operating_mode_rejects_invalid_terminal_id_before_network():
    session = FakeSession()
    with pytest.raises(ValueError, match="identificador válido"):
        MercadoPagoPointService(session=session).set_terminal_operating_mode(
            access_token="merchant-token",
            terminal_id="../another-terminal",
            operating_mode="PDV",
        )
    assert session.calls == []



def test_terminal_operating_mode_accepts_pax_identifier_returned_by_mercado_pago():
    terminal_id = "PAX_A910_SMARTPOS1493393770"
    session = FakeSession(FakeResponse(200, {
        "terminals": [{"id": terminal_id, "operating_mode": "PDV"}]
    }))
    result = MercadoPagoPointService(session=session).set_terminal_operating_mode(
        access_token="merchant-token",
        terminal_id=terminal_id,
        operating_mode="PDV",
    )
    assert result["terminals"][0]["id"] == terminal_id
    assert session.calls[0][0][0] == "PATCH"
    assert session.calls[0][1]["json"]["terminals"][0]["id"] == terminal_id


def test_create_order_accepts_pax_identifier_returned_by_mercado_pago():
    terminal_id = "PAX_A910_SMARTPOS1493393770"
    session = FakeSession()
    MercadoPagoPointService(session=session).create_order(
        access_token="merchant-token",
        terminal_id=terminal_id,
        amount="10.00",
        external_reference="sale_pax_1",
        description="Venta Point PAX",
        idempotency_key="point-pax-order-1",
    )
    assert session.calls[0][1]["json"]["config"]["point"]["terminal_id"] == terminal_id
