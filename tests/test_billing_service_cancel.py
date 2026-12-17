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



def test_manual_renew_pauses_mercado_pago_before_granting_period(monkeypatch):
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

        def update_preapproval(self, preapproval_id, payload):
            calls.append(("pause", preapproval_id, payload))
            return {"id": preapproval_id, "status": "paused"}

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

    provider_paused = BillingService.renew_manually(
        object(), subscription=subscription, user_id=99
    )

    assert provider_paused is True
    assert [item[0] for item in calls[:2]] == ["get", "pause"]
    local_call = next(item for item in calls if item[0] == "local")
    assert local_call[1]["renewal_enabled"] is False
    assert subscription.renewal_enabled is False
    assert subscription.auto_renew is False
    assert subscription.cancel_at_period_end is False
    metadata = json.loads(subscription.metadata_json)
    assert metadata["manual_renewal_mode"] is True
    assert metadata["mercadopago_manual_pause_status"] == "paused"
    assert metadata["mercadopago_preapproval_id"] == "preapproval-123"


def test_manual_renew_cancels_pending_preapproval_instead_of_pausing(monkeypatch):
    subscription = FakeSubscription()
    subscription.status = "expired"
    subscription.renewal_enabled = True
    subscription.auto_renew = True
    subscription.cancel_at_period_end = True
    calls = []

    class FakeMP:
        def get_preapproval(self, preapproval_id):
            calls.append(("get", preapproval_id))
            return {"id": preapproval_id, "status": "pending"}

        def cancel_preapproval(self, preapproval_id):
            calls.append(("cancel", preapproval_id))
            return {"id": preapproval_id, "status": "cancelled"}

        def update_preapproval(self, preapproval_id, payload):
            raise AssertionError("A pending preapproval cannot be paused")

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

    provider_paused = BillingService.renew_manually(
        object(), subscription=subscription, user_id=99
    )

    assert provider_paused is False
    assert [item[0] for item in calls[:2]] == ["get", "cancel"]
    local_call = next(item for item in calls if item[0] == "local")
    assert local_call[1]["renewal_enabled"] is False
    assert subscription.renewal_enabled is False
    assert subscription.auto_renew is False
    metadata = json.loads(subscription.metadata_json)
    assert metadata["manual_renewal_mode"] is True
    assert metadata["mercadopago_status"] == "cancelled"
    assert metadata["mercadopago_manual_pending_cancelled"] is True
    assert metadata["mercadopago_manual_pause_requested"] is False


def test_suspend_cancels_pending_preapproval_instead_of_pausing(monkeypatch):
    subscription = FakeSubscription()
    subscription.status = "active"
    calls = []

    class FakeMP:
        def get_preapproval(self, preapproval_id):
            calls.append(("get", preapproval_id))
            return {"id": preapproval_id, "status": "pending"}

        def cancel_preapproval(self, preapproval_id):
            calls.append(("cancel", preapproval_id))
            return {"id": preapproval_id, "status": "cancelled"}

        def update_preapproval(self, preapproval_id, payload):
            raise AssertionError("A pending preapproval cannot be paused")

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        ExpireSubscriptionCommand = staticmethod(lambda **kwargs: kwargs)

        @staticmethod
        def _subscription_action_key(action, value, user_id):
            return "suspend-key"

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

    BillingService.suspend_subscription(
        object(), subscription=subscription, user_id=99
    )

    assert [item[0] for item in calls[:3]] == ["get", "cancel", "local"]
    metadata = json.loads(subscription.metadata_json)
    assert metadata["mercadopago_suspension_status"] == "cancelled"




def test_manual_renew_does_not_change_local_subscription_if_mp_cannot_pause(monkeypatch):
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

        def update_preapproval(self, preapproval_id, payload):
            calls.append(("pause", preapproval_id, payload))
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
        raise AssertionError("manual renewal must fail when Mercado Pago does not confirm the pause")

    assert [item[0] for item in calls] == ["get", "pause"]
    assert subscription.renewal_enabled is True
    assert subscription.auto_renew is True
    assert subscription.cancel_at_period_end is True



def test_reactivate_paused_mercado_pago_contract_enables_automatic_renewal(monkeypatch):
    subscription = FakeSubscription()
    subscription.status = "active"
    subscription.updated_at = None
    subscription.ends_at = None
    subscription.next_billing_date = None
    subscription.renewal_enabled = False
    subscription.auto_renew = False
    subscription.metadata_json = json.dumps({
        "mercadopago_preapproval_id": "preapproval-123",
        "mercadopago_status": "paused",
        "manual_renewal_mode": True,
    })
    calls = []

    class FakeMP:
        def get_preapproval(self, preapproval_id):
            calls.append(("get", preapproval_id))
            return {"id": preapproval_id, "status": "paused"}

        def update_preapproval(self, preapproval_id, payload):
            calls.append(("resume", preapproval_id, payload))
            return {"id": preapproval_id, "status": "authorized"}

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        ReactivateSubscriptionCommand = staticmethod(lambda **kwargs: kwargs)

        @staticmethod
        def _subscription_action_key(action, value, user_id):
            return "reactivate-key"

        @staticmethod
        def run_command(db_session, command):
            calls.append(("local", command))
            subscription.renewal_enabled = True
            subscription.auto_renew = True

        @staticmethod
        def _set_metadata(value, updates):
            value.metadata_json = json.dumps({**json.loads(value.metadata_json), **updates})

        @staticmethod
        def active_subscription_for_company(company_id):
            return subscription

    monkeypatch.setattr("services.billing_service.MercadoPagoService", FakeMP)
    monkeypatch.setattr("services.billing_service.SubscriptionService", FakeSubscriptionService)
    monkeypatch.setattr(
        "services.billing_service.NotificationService.record_event",
        lambda *args, **kwargs: calls.append(("event", kwargs)),
    )

    BillingService.reactivate_subscription(object(), subscription=subscription, user_id=99)

    assert [item[0] for item in calls[:3]] == ["get", "resume", "local"]
    assert calls[1][2] == {"status": "authorized"}
    assert subscription.renewal_enabled is True
    assert subscription.auto_renew is True
    metadata = json.loads(subscription.metadata_json)
    assert metadata["manual_renewal_mode"] is False
    assert metadata["mercadopago_status"] == "authorized"


def test_reactivate_without_contract_creates_marketplace_authorization(monkeypatch):
    from types import SimpleNamespace

    subscription = FakeSubscription()
    subscription.status = "expired"
    subscription.plan_id = 7
    subscription.plan = None
    subscription.updated_at = None
    subscription.ends_at = None
    subscription.next_billing_date = None
    subscription.renewal_enabled = False
    subscription.auto_renew = False
    subscription.metadata_json = json.dumps({"manual_renewal_mode": True})
    calls = []

    company = SimpleNamespace(id=subscription.company_id, contact_email="cliente@example.com")
    plan = SimpleNamespace(id=7, name="Plan Test", price=1000, currency="ARS", duration_days=30)

    class FakeDB:
        def get(self, model, model_id):
            name = getattr(model, "__name__", "")
            if name == "Company":
                return company
            if name == "Plan":
                return plan
            return None

        def flush(self):
            calls.append(("flush",))

    class FakeMPSubscriptionService:
        @staticmethod
        def create(**kwargs):
            calls.append(("create", kwargs["payer_email"]))
            FakeSubscriptionService._set_metadata(
                subscription,
                {
                    "mercadopago_preapproval_id": "new-preapproval",
                    "mercadopago_status": "pending",
                    "mercadopago_payer_email": kwargs["payer_email"],
                },
            )
            return {
                "id": "new-preapproval",
                "status": "pending",
                "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?id=new-preapproval",
            }

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        @staticmethod
        def _set_metadata(value, updates):
            value.metadata_json = json.dumps({**json.loads(value.metadata_json), **updates})

    monkeypatch.setattr(
        "services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create",
        FakeMPSubscriptionService.create,
    )
    monkeypatch.setattr(
        "config.billing_config.load_billing_config",
        lambda: SimpleNamespace(
            notification_url="https://example.com/webhook",
            success_url="https://example.com/success",
        ),
    )
    monkeypatch.setattr("services.billing_service.SubscriptionService", FakeSubscriptionService)
    monkeypatch.setattr(
        "services.billing_service.NotificationService.record_event",
        lambda *args, **kwargs: calls.append(("event", kwargs)),
    )

    result = BillingService.reactivate_subscription(
        FakeDB(), subscription=subscription, user_id=99, origin="superadmin"
    )

    assert result is subscription
    assert calls[0] == ("create", "cliente@example.com")
    metadata = json.loads(subscription.metadata_json)
    assert metadata["mercadopago_preapproval_id"] == "new-preapproval"
    assert metadata["mercadopago_reactivation_init_point"].startswith("https://www.mercadopago.com.ar/")
    assert metadata["manual_renewal_mode"] is False
    assert subscription.renewal_enabled is False
    assert subscription.auto_renew is False



def test_manual_renew_refuses_to_run_while_payment_is_pending(monkeypatch):
    subscription = FakeSubscription()
    subscription.status = "expired"
    subscription.renewal_enabled = True
    calls = []

    class PendingPaymentQuery:
        def filter(self, *args, **kwargs):
            calls.append(("filter",))
            return self

        def count(self):
            return 1

    class FakeDB:
        def query(self, model):
            calls.append(("query", model.__name__))
            return PendingPaymentQuery()

    class FakeSubscriptionService:
        @staticmethod
        def _metadata_dict(value):
            return json.loads(value.metadata_json)

        @staticmethod
        def active_subscription_for_company(company_id):
            return subscription

    class FakeMP:
        def __init__(self):
            raise AssertionError("Mercado Pago must not be changed while a payment is pending")

    monkeypatch.setattr("services.billing_service.SubscriptionService", FakeSubscriptionService)
    monkeypatch.setattr("services.billing_service.MercadoPagoService", FakeMP)

    try:
        BillingService.renew_manually(FakeDB(), subscription=subscription, user_id=99)
    except RuntimeError as exc:
        assert "pago pendiente o en proceso" in str(exc)
    else:
        raise AssertionError("manual renewal must be blocked while a payment is pending")

    assert calls[0][0] == "query"
    assert subscription.renewal_enabled is True
