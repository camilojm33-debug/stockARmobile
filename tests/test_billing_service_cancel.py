import json

from services.billing_service import BillingService


class FakeSubscription:
    company_id = 10
    id = 20
    metadata_json = json.dumps({"mercadopago_preapproval_id": "preapproval-123"})


def test_cancel_subscription_cancels_remote_before_local(monkeypatch):
    subscription = FakeSubscription()
    calls = []

    class FakeMP:
        def get_preapproval(self, preapproval_id):
            calls.append(("get", preapproval_id))
            return {"id": preapproval_id, "status": "authorized"}

        def cancel_preapproval(self, preapproval_id):
            calls.append(("cancel", preapproval_id))
            return {"id": preapproval_id, "status": "canceled"}

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        CancelSubscriptionCommand = staticmethod(lambda **kwargs: kwargs)

        @staticmethod
        def run_command(db_session, command):
            calls.append(("local", command))

        @staticmethod
        def _set_metadata(value, updates):
            value.metadata_json = json.dumps({**json.loads(value.metadata_json), **updates})

    monkeypatch.setattr("services.billing_service.MercadoPagoService", FakeMP)
    monkeypatch.setattr("services.billing_service.SubscriptionService", FakeSubscriptionService)
    monkeypatch.setattr(
        "services.billing_service.NotificationService.record_event",
        lambda *args, **kwargs: calls.append(("event", kwargs)),
    )

    BillingService.cancel_subscription(object(), subscription=subscription, user_id=99)

    assert [item[0] for item in calls[:2]] == ["get", "cancel"]
    assert any(item[0] == "local" for item in calls)
    assert json.loads(subscription.metadata_json)["mercadopago_cancellation_requested"] is True



def test_manual_renew_cancels_mercado_pago_before_granting_period(monkeypatch):
    subscription = FakeSubscription()
    subscription.status = "expired"
    subscription.updated_at = None
    subscription.ends_at = None
    subscription.next_billing_date = None
    subscription.renewal_enabled = True
    subscription.auto_renew = True
    subscription.cancel_at_period_end = True
    calls = []

    class FakeMP:
        def get_preapproval(self, preapproval_id):
            calls.append(("get", preapproval_id))
            return {"id": preapproval_id, "status": "authorized"}

        def cancel_preapproval(self, preapproval_id):
            calls.append(("cancel", preapproval_id))
            return {"id": preapproval_id, "status": "canceled"}

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        @staticmethod
        def active_subscription_for_company(company_id):
            return subscription

        RenewSubscriptionCommand = staticmethod(lambda **kwargs: kwargs)

        @staticmethod
        def _subscription_action_key(action, value, user_id):
            calls.append(("idempotency", action, user_id))
            return "manual-renew-key"

        @staticmethod
        def run_command(db_session, command):
            calls.append(("local", command))

        @staticmethod
        def _set_metadata(value, updates):
            value.metadata_json = json.dumps({**json.loads(value.metadata_json), **updates})

    monkeypatch.setattr("services.billing_service.MercadoPagoService", FakeMP)
    monkeypatch.setattr("services.billing_service.SubscriptionService", FakeSubscriptionService)
    monkeypatch.setattr(
        "services.billing_service.NotificationService.record_event",
        lambda *args, **kwargs: calls.append(("event", kwargs)),
    )

    provider_cancelled = BillingService.renew_manually(
        object(), subscription=subscription, user_id=99
    )

    assert provider_cancelled is True
    assert [item[0] for item in calls[:2]] == ["get", "cancel"]
    local_call = next(item for item in calls if item[0] == "local")
    assert local_call[1]["renewal_enabled"] is False
    assert subscription.renewal_enabled is False
    assert subscription.auto_renew is False
    assert subscription.cancel_at_period_end is False
    metadata = json.loads(subscription.metadata_json)
    assert metadata["manual_renewal_mode"] is True
    assert metadata["mercadopago_cancellation_status"] == "canceled"
    assert metadata["mercadopago_preapproval_id"] == "preapproval-123"



def test_manual_renew_does_not_change_local_subscription_if_mp_cannot_cancel(monkeypatch):
    subscription = FakeSubscription()
    subscription.status = "expired"
    subscription.updated_at = None
    subscription.ends_at = None
    subscription.next_billing_date = None
    subscription.renewal_enabled = True
    subscription.auto_renew = True
    subscription.cancel_at_period_end = True
    calls = []

    class FakeMP:
        def get_preapproval(self, preapproval_id):
            calls.append(("get", preapproval_id))
            return {"id": preapproval_id, "status": "authorized"}

        def cancel_preapproval(self, preapproval_id):
            calls.append(("cancel", preapproval_id))
            return {"id": preapproval_id, "status": "authorized"}

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        RenewSubscriptionCommand = staticmethod(lambda **kwargs: kwargs)

        @staticmethod
        def active_subscription_for_company(company_id):
            return subscription

        @staticmethod
        def run_command(db_session, command):
            calls.append(("local", command))

        @staticmethod
        def _set_metadata(value, updates):
            value.metadata_json = json.dumps({**json.loads(value.metadata_json), **updates})

    monkeypatch.setattr("services.billing_service.MercadoPagoService", FakeMP)
    monkeypatch.setattr("services.billing_service.SubscriptionService", FakeSubscriptionService)
    monkeypatch.setattr(
        "services.billing_service.NotificationService.record_event",
        lambda *args, **kwargs: calls.append(("event", kwargs)),
    )

    try:
        BillingService.renew_manually(object(), subscription=subscription, user_id=99)
    except RuntimeError as exc:
        assert "La renovación manual no fue aplicada" in str(exc)
    else:
        raise AssertionError("manual renewal must fail when Mercado Pago does not confirm cancellation")

    assert [item[0] for item in calls] == ["get", "cancel"]
    assert subscription.renewal_enabled is True
    assert subscription.auto_renew is True
    assert subscription.cancel_at_period_end is True
