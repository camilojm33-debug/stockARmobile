import json
from copy import deepcopy

import pytest
from flask_login import login_user

import app as stock_app
from app import Company, Payment, PaymentHistory, Plan, Subscription, User, db
from services.ai_agent.config_service import update_ai_preferences
from services.ai_agent.subscription_service import AISubscriptionService
from services.payment_flow import (
    FLOW_AI_ORDER,
    FLOW_AI_SUBSCRIPTION,
    FLOW_OTHER,
    FLOW_POS,
    FLOW_STANDARD,
    ai_subscription_payment_filter,
    payment_flow,
    standard_subscription_payment_filter,
    subscription_revenue_payment_filter,
)
from services.subscription_service import SubscriptionService
from services.webhook_service import WebhookService


@pytest.fixture
def subscription_app():
    stock_app.app.config["TESTING"] = True
    stock_app.app.config["WTF_CSRF_ENABLED"] = False
    stock_app.app.config["SERVER_NAME"] = "localhost"
    stock_app.app.config["APP_URL"] = "http://test.local"

    with stock_app.app.app_context():
        db.drop_all()
        db.create_all()
        yield stock_app.app
        db.session.remove()
        db.drop_all()


def _tenant_with_standard_subscription():
    company = Company(name="Empresa Separada", active=True, contact_email="admin@test.local")
    db.session.add(company)
    db.session.flush()
    user = User(username="admin_sep", email="admin@test.local", password_hash="x", role="admin", active=True, company_id=company.id)
    plan = Plan(code="standard", name="Standard", price=1000, currency="ARS", duration_days=30, active=True)
    db.session.add_all([user, plan])
    db.session.flush()
    subscription = Subscription(company_id=company.id, plan_id=plan.id, status=SubscriptionService.STATE_ACTIVE, renewal_enabled=True, auto_renew=True)
    db.session.add(subscription)
    db.session.commit()
    return company, user, plan, subscription


def _tenant_without_standard_subscription():
    company = Company(name="Empresa Solo IA", active=True, contact_email="solo-ia@test.local")
    db.session.add(company)
    db.session.flush()
    user = User(username="solo_ia", email="solo-ia@test.local", password_hash="x", role="admin", active=True, company_id=company.id)
    plan = Plan(code="standard", name="Standard", price=1000, currency="ARS", duration_days=30, active=True)
    db.session.add_all([user, plan])
    db.session.commit()
    return company, user, plan


def _login(client, user):
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True


def _mock_preapproval(monkeypatch, *, created_id="ai-pre-new", init_point="https://mp.test/ai-new"):
    calls = []
    contracted_amounts = {}

    def create_preapproval(self, **kwargs):
        calls.append(("create", kwargs))
        contracted_amounts[created_id] = float(kwargs["amount"])
        return {
            "id": created_id,
            "init_point": init_point,
            "status": "pending",
            "auto_recurring": {"transaction_amount": contracted_amounts[created_id]},
        }

    def get_preapproval(self, preapproval_id):
        calls.append(("get", preapproval_id))
        return {
            "id": preapproval_id,
            "init_point": f"https://mp.test/{preapproval_id}",
            "status": "pending",
            "auto_recurring": {"transaction_amount": contracted_amounts.get(preapproval_id)},
        }

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.create_preapproval", create_preapproval)
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.get_preapproval", get_preapproval)
    return calls


def _standard_snapshot(subscription):
    db.session.refresh(subscription)
    return {
        "id": subscription.id,
        "plan_id": subscription.plan_id,
        "status": subscription.status,
        "renewal_enabled": subscription.renewal_enabled,
        "auto_renew": subscription.auto_renew,
        "metadata_json": subscription.metadata_json,
    }


def test_standard_active_ai_missing_can_start_ai_checkout(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    calls = _mock_preapproval(monkeypatch)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})

    assert response.status_code == 302
    assert "/admin/portal?" in response.headers["Location"]
    assert "checkout=ai_created" in response.headers["Location"]
    assert "ai_preapproval_id=" in response.headers["Location"]
    portal = client.get(response.headers["Location"])
    html = portal.get_data(as_text=True)
    assert portal.status_code == 200
    assert "CHECKOUT LISTO" in html
    assert "Abrir Mercado Pago" in html
    assert "Cancelar autorización mensual" in html
    assert calls[0][0] == "create"
    assert calls[0][1]["amount"] == AISubscriptionService.plan_amount_ars("inicio")
    assert "ai_subscription:true" in calls[0][1]["external_reference"]
    assert AISubscriptionService.get_status(company)["status"] == "PENDIENTE"
    assert _standard_snapshot(subscription) == before


def test_ai_recurring_checkout_reuses_attempt_after_ambiguous_mp_timeout(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    standard_before = _standard_snapshot(subscription)
    seen_references = []
    client = subscription_app.test_client()
    _login(client, user)

    def timeout_after_mp_may_have_created(self, **kwargs):
        seen_references.append(kwargs["external_reference"])
        raise RuntimeError("simulated network timeout after request")

    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.create_preapproval",
        timeout_after_mp_may_have_created,
    )
    first = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "inicio", "payment_method": "automatic"},
    )
    assert first.status_code in {302, 409, 500}
    first_status = AISubscriptionService.get_status(company)
    first_attempt = first_status["mercadopago_create_attempt_reference"]
    assert first_attempt
    assert first_status["mercadopago_create_attempt_plan_code"] == "inicio"

    def successful_idempotent_retry(self, **kwargs):
        seen_references.append(kwargs["external_reference"])
        return {
            "id": "ai-pre-recovered",
            "status": "pending",
            "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=ai-pre-recovered",
        }

    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.create_preapproval",
        successful_idempotent_retry,
    )
    second = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "inicio", "payment_method": "automatic"},
    )

    assert second.status_code == 302
    assert seen_references == [first_attempt, first_attempt]
    current_ai = AISubscriptionService.get_status(company)
    assert current_ai["mercadopago_preapproval_id"] == "ai-pre-recovered"
    assert current_ai["mercadopago_create_attempt_reference"] is None
    assert current_ai["mercadopago_create_attempt_plan_code"] is None
    assert _standard_snapshot(subscription) == standard_before


def test_ai_plans_page_posts_directly_to_ai_checkout(subscription_app):
    _, user, _, _ = _tenant_with_standard_subscription()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/agentes-ia/planes")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'action="/admin/subscription/ai-agent/checkout"' in html
    assert 'name="payment_method" value="automatic"' in html
    assert 'name="payment_method" value="qr"' in html
    assert '>Contratar<' not in html
    assert 'data-mp-checkout-mode="new-tab"' in html
    # Regression: recurring checkout must navigate explicitly after its AJAX
    # response rather than relying solely on a cross-origin form POST redirect.
    assert "X-Requested-With" in html
    assert "response.redirected" in html
    assert "window.location.assign(checkoutUrl.href)" in html
    assert "Conectando con Mercado Pago" in html


def test_pending_ai_automatic_checkout_form_skips_global_loading_overlay(subscription_app):
    company, user, _, _ = _tenant_with_standard_subscription()
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "negocio",
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "mercadopago_preapproval_id": "ai-pre-pending",
            "mercadopago_status": "pending",
            "checkout_method": "automatic",
        },
    )
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/agentes-ia/planes")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'action="/admin/subscription/ai-agent/checkout" data-mp-external-checkout="true" data-mp-checkout-mode="new-tab" class="d-grid gap-2"' in html
    assert "Continuar autorización mensual" in html


def test_standard_recurring_checkout_refuses_free_trial_fallback(subscription_app, monkeypatch):
    company, user, plan, _ = _tenant_with_standard_subscription()
    plan.code = "trial"
    plan.name = "Trial"
    plan.price = 0
    db.session.commit()
    calls = []

    def unexpected_preapproval(**kwargs):
        calls.append(kwargs)
        raise AssertionError("Free Trial must never be sent to Mercado Pago as a recurring subscription.")

    monkeypatch.setattr(
        "services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create",
        unexpected_preapproval,
    )
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/mercadopago/create", data={})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("#planes-disponibles")
    assert calls == []

    portal = client.get("/admin/portal")
    html = portal.get_data(as_text=True)
    assert portal.status_code == 200
    assert "Autorizar cobro mensual" not in html
    assert "Elegí un plan pago en “StockArMobile”" in html


def test_cancelled_payment_is_not_labelled_as_rejected():
    from company_billing import _payment_status_badge

    assert _payment_status_badge("cancelled")["label"] == "Cancelado"
    assert _payment_status_badge("canceled")["label"] == "Cancelado"
    assert _payment_status_badge("rejected")["label"] == "Rechazado"


def test_standard_plan_selection_redirects_directly_to_mercadopago(subscription_app, monkeypatch):
    _, user, _, _ = _tenant_with_standard_subscription()

    def fake_checkout(*args, **kwargs):
        return {"preference": {"id": "pref-direct", "init_point": "https://mp.test/standard-direct"}}

    monkeypatch.setattr("company_billing.BillingService.create_checkout_for_plan", fake_checkout)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/checkout", data={"direct_checkout": "1"})

    assert response.status_code == 302
    assert response.headers["Location"] == "https://mp.test/standard-direct"


def test_standard_recurring_checkout_reuses_in_process_preapproval(monkeypatch):
    from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

    class DummyPlan:
        id = 1
        name = "Standard"
        price = 1000
        currency = "ARS"

    class DummySubscription:
        metadata_json = json.dumps({"mercadopago_preapproval_id": "preapproval-in-process"})

    class DummyCompany:
        id = 1

    calls = []
    monkeypatch.setattr(
        "services.mercadopago_subscription_service.MercadoPagoService.get_preapproval",
        lambda self, preapproval_id: {
            "id": preapproval_id,
            "status": "in_process",
            "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=preapproval-in-process",
        },
    )
    monkeypatch.setattr(
        "services.mercadopago_subscription_service.SubscriptionService._metadata_dict",
        lambda subscription: json.loads(subscription.metadata_json),
    )
    monkeypatch.setattr(
        "services.mercadopago_subscription_service.SubscriptionService._set_metadata",
        lambda subscription, updates: calls.append(updates),
    )

    result = MercadoPagoSubscriptionService.create(
        db_session=None,
        company=DummyCompany(),
        subscription=DummySubscription(),
        plan=DummyPlan(),
        payer_email="admin@example.com",
        notification_url="https://stockarmobile.com/webhook",
        back_url="https://stockarmobile.com/portal",
    )

    assert result["status"] == "in_process"
    assert result["init_point"].startswith("https://www.mercadopago.com.ar/")
    assert calls == [{
        "mercadopago_status": "in_process",
        "mercadopago_external_reference": None,
        "mercadopago_creation_pending": False,
        "checkout_method": "automatic",
        "checkout_cancelled": False,
        "payment_method": "mercadopago_subscription",
    }]


def test_subscription_portal_uses_separate_ai_payment_method_forms(subscription_app):
    _, user, _, _ = _tenant_with_standard_subscription()
    db.session.add(Plan(code="entrepreneur", name="Emprendedor", price=12000, currency="ARS", duration_days=30, active=True))
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/admin/portal")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'action="/admin/subscription/ai-agent/checkout"' in html
    assert 'type="hidden" name="payment_method" value="automatic"' in html
    assert 'action="/admin/subscription/mercadopago/create"' in html
    assert '>Suscripción mensual automática</button>' in html
    assert '>Pagar este plan con QR</button>' in html
    assert 'action="/admin/checkout"' in html
    assert 'name="plan_id"' in html
    assert 'type="hidden" name="payment_method" value="qr"' in html
    assert 'type="submit" name="payment_method"' not in html
    assert 'data-mp-external-checkout="true"' in html


def test_subscription_management_actions_appear_near_plan_choices(subscription_app):
    _, user, _, _ = _tenant_with_standard_subscription()
    db.session.add(Plan(code="entrepreneur", name="Emprendedor", price=12000, currency="ARS", duration_days=30, active=True))
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/admin/portal")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    # Keep management actions visible directly after the subscription summary,
    # before the two plan-selection areas, without changing payment flows.
    overview = html.index('class="product-overview')
    management = html.index('class="admin-actions mb-5"')
    ai_plans = html.index('id="planes-ia"')
    standard_plans = html.index('id="planes-disponibles"')
    assert overview < management < ai_plans < standard_plans
    assert "Actualizar plan" in html
    assert 'action="/admin/subscription/mercadopago/create"' in html


def test_standard_plan_change_offers_qr_and_monthly_destinations(subscription_app):
    _, user, _, _ = _tenant_with_standard_subscription()
    target_plan = Plan(code="standard_upgrade", name="Standard Upgrade", price=2000, currency="ARS", duration_days=30, active=True)
    db.session.add(target_plan)
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get(f"/admin/portal?selected_plan_id={target_plan.id}")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'action="/admin/subscription/change"' in html
    assert 'name="payment_method" value="qr"' in html
    assert 'action="/admin/subscription/mercadopago/create"' in html
    # Este botón crea una suscripción mensual recurrente; direct_checkout pertenece
    # al selector estándar de planes, no a este endpoint de autorización automática.
    assert 'data-mp-external-checkout="true"' in html
    assert "Pagar con QR" in html
    assert "Suscripción mensual en Mercado Pago" in html


def test_standard_qr_checkout_preview_recovers_from_session_when_history_lookup_misses(subscription_app):
    import company_billing
    from flask import session

    company, user, plan, subscription = _tenant_with_standard_subscription()
    # Older/pending records can lack this metadata even though this exact
    # tenant-scoped session entry was written by the QR checkout route.
    SubscriptionService._set_metadata(subscription, {"checkout_method": ""})
    db.session.commit()

    with subscription_app.test_request_context(
        "/admin/portal?checkout=created&checkout_subscription_id="
        f"{subscription.id}&checkout_preference_id=qr-pref-123"
    ):
        session["standard_qr_checkout_preview"] = {
            "company_id": company.id,
            "subscription_id": subscription.id,
            "preference_id": "qr-pref-123",
            "checkout_url": "https://www.mercadopago.com.ar/checkout/v1/redirect?pref_id=qr-pref-123",
        }

        preview = company_billing._session_standard_qr_preview(
            company,
            subscription_id=subscription.id,
            preference_id="qr-pref-123",
        )

        assert preview is not None
        assert preview["kind"] == "commercial_subscription"
        assert preview["status"] == "pending"
        assert preview["plan_name"] == plan.name
        assert preview["preference_id"] == "qr-pref-123"
        assert preview["qr_data_uri"].startswith("data:image/png;base64,")

        # A different tenant or preference must never reuse the remembered QR.
        other_company = Company(name="Otra empresa", active=True, contact_email="otra@test.local")
        db.session.add(other_company)
        db.session.commit()
        assert company_billing._session_standard_qr_preview(
            other_company,
            subscription_id=subscription.id,
            preference_id="qr-pref-123",
        ) is None
        assert company_billing._session_standard_qr_preview(
            company,
            subscription_id=subscription.id,
            preference_id="other-pref",
        ) is None


def test_pending_standard_checkout_can_be_replaced_with_cheaper_plan(subscription_app, monkeypatch):
    company, user, _, active_subscription = _tenant_with_standard_subscription()
    premium = Plan(code="premium", name="Premium", price=54999, currency="ARS", duration_days=30, active=True)
    cheaper = Plan(code="entrepreneur", name="Emprendedor", price=12999, currency="ARS", duration_days=30, active=True)
    db.session.add_all([premium, cheaper])
    db.session.flush()
    command = SubscriptionService.ChangePlanCommand(
        company_id=company.id,
        plan_id=premium.id,
        actor_user_id=user.id,
        actor_role=user.role,
        origin="portal_confirm",
        idempotency_key="pending-premium-checkout",
    )
    pending_result = SubscriptionService.run_command(db.session, command)
    old_pending = db.session.get(Subscription, pending_result.subscription_id)
    from services.billing_notification_service import NotificationService

    NotificationService.record_event(
        db.session,
        company_id=company.id,
        subscription_id=old_pending.id,
        event="checkout_preference_created",
        detail="Preference old-premium para Premium",
        source="mercadopago",
        status="pending",
        event_id="old-premium-preference",
        payload={"id": "old-premium-preference", "init_point": "https://mp.test/old-premium"},
        user_id=user.id,
    )
    db.session.commit()
    old_pending_id = old_pending.id
    cheaper_id = cheaper.id
    created = {}

    def create_checkout(self, *, db_session, company, plan, user, subscription):
        created["subscription"] = subscription
        return {
            "subscription": subscription,
            "preference": {"id": "cheaper-preference", "init_point": "https://mp.test/cheaper"},
        }

    monkeypatch.setattr("company_billing.BillingService.create_checkout_for_plan", create_checkout)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/change", data={"plan_id": cheaper_id})

    assert response.status_code == 302
    assert "checkout_preference_id=cheaper-preference" in response.headers["Location"]
    assert created["subscription"].plan_id == cheaper_id
    db.session.refresh(old_pending)
    db.session.refresh(active_subscription)
    assert old_pending.status == SubscriptionService.STATE_CANCELLED
    assert SubscriptionService._metadata_dict(old_pending)["checkout_superseded"] is True
    assert active_subscription.status == SubscriptionService.STATE_ACTIVE
    assert Subscription.query.filter_by(company_id=company.id, plan_id=cheaper_id, status=SubscriptionService.STATE_PENDING_PAYMENT).count() == 1


def test_plan_change_replacement_is_blocked_when_old_payment_is_in_process(subscription_app, monkeypatch):
    company, user, _, _ = _tenant_with_standard_subscription()
    premium = Plan(code="premium_in_process", name="Premium", price=54999, currency="ARS", duration_days=30, active=True)
    cheaper = Plan(code="entrepreneur_in_process", name="Emprendedor", price=12999, currency="ARS", duration_days=30, active=True)
    db.session.add_all([premium, cheaper])
    db.session.flush()
    result = SubscriptionService.run_command(
        db.session,
        SubscriptionService.ChangePlanCommand(
            company_id=company.id,
            plan_id=premium.id,
            actor_user_id=user.id,
            actor_role=user.role,
            origin="portal_confirm",
            idempotency_key="pending-premium-in-process",
        ),
    )
    pending = db.session.get(Subscription, result.subscription_id)
    from services.billing_notification_service import NotificationService

    NotificationService.record_event(
        db.session,
        company_id=company.id,
        subscription_id=pending.id,
        event="checkout_preference_created",
        detail="Preference old-premium-in-process",
        source="mercadopago",
        status="pending",
        event_id="old-premium-in-process-preference",
        payload={"id": "old-premium-in-process-preference", "init_point": "https://mp.test/old-premium"},
        user_id=user.id,
    )
    payment = Payment(
        payment_id="12345678901",
        preference_id="old-premium-in-process-preference",
        external_reference="old-premium-in-process",
        company_id=company.id,
        subscription_id=pending.id,
        user_id=user.id,
        amount=54999,
        currency="ARS",
        status="in_process",
        provider="mercadopago",
    )
    db.session.add(payment)
    db.session.commit()
    pending_id = pending.id
    cheaper_id = cheaper.id
    calls = []
    monkeypatch.setattr(
        "company_billing.BillingService.create_checkout_for_plan",
        lambda *args, **kwargs: calls.append("created"),
    )
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/change", data={"plan_id": cheaper_id})

    assert response.status_code == 302
    assert f"checkout_subscription_id={pending_id}" in response.headers["Location"]
    assert calls == []
    db.session.refresh(pending)
    assert pending.status == SubscriptionService.STATE_PENDING_PAYMENT
    assert Subscription.query.filter_by(company_id=company.id, plan_id=cheaper_id).count() == 0


def test_pending_standard_monthly_checkout_can_be_replaced_with_cheaper_plan(subscription_app, monkeypatch):
    company, user, _, active_subscription = _tenant_with_standard_subscription()
    premium = Plan(code="premium_monthly", name="Premium", price=54999, currency="ARS", duration_days=30, active=True)
    cheaper = Plan(code="entrepreneur_monthly", name="Emprendedor", price=12999, currency="ARS", duration_days=30, active=True)
    db.session.add_all([premium, cheaper])
    db.session.flush()
    result = SubscriptionService.run_command(
        db.session,
        SubscriptionService.ChangePlanCommand(
            company_id=company.id,
            plan_id=premium.id,
            actor_user_id=user.id,
            actor_role=user.role,
            origin="portal_confirm",
            idempotency_key="pending-premium-monthly",
        ),
    )
    old_pending = db.session.get(Subscription, result.subscription_id)
    SubscriptionService._set_metadata(
        old_pending,
        {"mercadopago_preapproval_id": "old-premium-preapproval", "mercadopago_status": "pending"},
    )
    db.session.commit()
    cheaper_id = cheaper.id
    calls = []

    def get_preapproval(self, preapproval_id):
        calls.append(("get", preapproval_id))
        return {"id": preapproval_id, "status": "pending"}

    def cancel_preapproval(self, preapproval_id):
        calls.append(("cancel", preapproval_id))
        return {"id": preapproval_id, "status": "cancelled"}

    def create_preapproval(*, db_session, company, subscription, plan, payer_email, notification_url, back_url):
        calls.append(("create", subscription.plan_id))
        return {"id": "cheaper-preapproval", "init_point": "https://mp.test/cheaper-monthly", "status": "pending"}

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.get_preapproval", get_preapproval)
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", cancel_preapproval)
    monkeypatch.setattr("services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create", create_preapproval)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/mercadopago/create", data={"plan_id": cheaper_id})

    assert response.status_code == 302
    assert "checkout=created" in response.headers["Location"]
    assert "checkout_subscription_id=" in response.headers["Location"]
    assert calls == [
        ("get", "old-premium-preapproval"),
        ("cancel", "old-premium-preapproval"),
        ("create", cheaper_id),
    ]
    db.session.refresh(old_pending)
    db.session.refresh(active_subscription)
    assert old_pending.status == SubscriptionService.STATE_CANCELLED
    assert active_subscription.status == SubscriptionService.STATE_ACTIVE
    assert Subscription.query.filter_by(company_id=company.id, plan_id=cheaper_id, status=SubscriptionService.STATE_PENDING_PAYMENT).count() == 1


def test_standard_active_ai_active_blocks_same_ai_plan_only(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    calls = _mock_preapproval(monkeypatch)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/agentes-ia/planes")
    assert calls == []
    assert AISubscriptionService.get_status(company)["status"] == "ACTIVA"
    assert _standard_snapshot(subscription) == before


def test_standard_active_ai_active_different_plan_does_not_cancel_or_create(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre-old"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    before = _standard_snapshot(subscription)
    calls = _mock_preapproval(monkeypatch, created_id="ai-pre-new-plan", init_point="https://mp.test/ai-new-plan")
    cancelled = []

    def cancel_preapproval(self, preapproval_id):
        cancelled.append(preapproval_id)
        return {"id": preapproval_id, "status": "canceled"}

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", cancel_preapproval)
    monkeypatch.setattr(AISubscriptionService, "_get_mp_preapproval", lambda company: {"id": "ai-pre", "status": "pending"})
    client = subscription_app.test_client()
    _login(client, user)

    plans_page = client.get("/agentes-ia/planes")
    plans_html = plans_page.get_data(as_text=True)
    assert plans_page.status_code == 200
    assert 'var subscriptionStatus="ACTIVA"' in plans_html
    assert "Ya hay un plan IA activo" in plans_html

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "vendedor", "payment_method": "automatic"})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/agentes-ia/planes")
    assert cancelled == []
    assert calls == []
    assert AISubscriptionService.get_status(company) == ai_before
    assert _standard_snapshot(subscription) == before


def test_standard_active_ai_pending_can_continue_same_ai_checkout(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "PENDIENTE", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre", "mercadopago_external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:ai-pre", "checkout_method": "automatic"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    calls = _mock_preapproval(monkeypatch)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})

    assert response.status_code == 302
    assert "/admin/portal?" in response.headers["Location"]
    assert "checkout=ai_created" in response.headers["Location"]
    assert calls == [("get", "ai-pre")]
    assert AISubscriptionService.get_status(company)["status"] == "PENDIENTE"
    assert _standard_snapshot(subscription) == before


def test_pending_ai_checkout_locks_other_method_and_keeps_standard_independent(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "vendedor",
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "mercadopago_preapproval_id": "ai-pre-locked",
            "mercadopago_status": "pending",
            "checkout_method": "qr",
        },
    )
    db.session.commit()
    calls = []

    def get_preapproval(self, preapproval_id):
        calls.append(("get", preapproval_id))
        return {"id": preapproval_id, "status": "pending", "init_point": "https://mp.test/legacy-ai-locked"}

    def cancel_preapproval(self, preapproval_id):
        calls.append(("cancel", preapproval_id))
        return {"id": preapproval_id, "status": "cancelled"}

    def create_qr_preference(self, **kwargs):
        calls.append(("create_qr", kwargs))
        return {"id": "ai-qr-pref-locked", "init_point": "https://mp.test/ai-qr-locked"}

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.get_preapproval", get_preapproval)
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", cancel_preapproval)
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.create_ai_subscription_qr_preference", create_qr_preference)
    client = subscription_app.test_client()
    _login(client, user)

    continue_qr = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "vendedor", "payment_method": "qr"},
    )
    qr_payment = Payment.query.filter_by(company_id=company.id, provider="mercadopago_ai_qr").first()
    alternate_method = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "vendedor", "payment_method": "automatic"},
    )
    portal = client.get("/admin/portal")
    html = portal.get_data(as_text=True)

    assert continue_qr.status_code == 302
    assert f"ai_qr_payment_id={qr_payment.id}" in continue_qr.headers["Location"]
    assert alternate_method.status_code == 302
    assert f"ai_qr_payment_id={qr_payment.id}" in alternate_method.headers["Location"]
    assert [call[0] for call in calls] == ["get", "cancel", "create_qr"]
    assert AISubscriptionService.get_status(company)["status"] == "CANCELADA"
    assert qr_payment.status == "pending"
    assert "Pago QR pendiente" in html or "Pago único de 30 días" in html
    assert 'data-ai-checkout-method=""' in html
    assert 'data-standard-checkout-method=""' in html
    assert _standard_snapshot(subscription) == before

    ai_plans = client.get("/agentes-ia/planes")
    ai_plans_html = ai_plans.get_data(as_text=True)
    assert ai_plans.status_code == 200
    assert 'var pendingQrPlanCode="vendedor"' in ai_plans_html
    assert "Continuar con QR" in ai_plans_html
    assert "Pago QR pendiente" in ai_plans_html or "Pago QR pendiente:" in ai_plans_html


@pytest.mark.parametrize(
    ("checkout_method", "attempt_endpoint"),
    [
        ("qr", "/admin/subscription/mercadopago/create"),
        ("automatic", "/admin/checkout"),
    ],
)
def test_standard_pending_checkout_locks_only_the_other_method(subscription_app, monkeypatch, checkout_method, attempt_endpoint):
    company, user, plan, subscription = _tenant_with_standard_subscription()
    metadata = {"checkout_method": checkout_method}
    if checkout_method == "automatic":
        metadata.update({"mercadopago_preapproval_id": "standard-pre-locked", "mercadopago_status": "pending"})
    SubscriptionService._set_metadata(subscription, metadata)
    db.session.commit()
    if checkout_method == "qr":
        from services.billing_notification_service import NotificationService

        NotificationService.record_event(
            db.session,
            company_id=company.id,
            subscription_id=subscription.id,
            event="checkout_preference_created",
            detail="Pending standard QR",
            source="mercadopago",
            status="pending",
            event_id="standard-qr-locked",
            payload={"id": "standard-qr-locked", "init_point": "https://mp.test/standard-qr"},
            user_id=user.id,
        )
        db.session.commit()

    created = []
    monkeypatch.setattr(
        "company_billing.BillingService.create_checkout_for_plan",
        lambda *args, **kwargs: created.append("qr"),
    )
    monkeypatch.setattr(
        "services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create",
        lambda *args, **kwargs: created.append("automatic"),
    )
    client = subscription_app.test_client()
    _login(client, user)

    if attempt_endpoint.endswith("/checkout"):
        response = client.post(attempt_endpoint, data={"plan_id": plan.id})
    else:
        response = client.post(attempt_endpoint, data={"plan_id": plan.id})
    portal = client.get("/admin/portal")
    html = portal.get_data(as_text=True)

    assert response.status_code == 302
    assert created == []
    assert f'data-standard-checkout-method="{checkout_method}"' in html
    assert 'data-ai-checkout-status=""' in html
    assert subscription.status == SubscriptionService.STATE_ACTIVE


def test_ai_pending_abandoned_checkout_remains_pending(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    calls = _mock_preapproval(monkeypatch, created_id="ai-pre-abandoned", init_point="https://mp.test/abandoned")
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})

    assert response.status_code == 302
    assert "/admin/portal?" in response.headers["Location"]
    assert "checkout=ai_created" in response.headers["Location"]
    assert calls[0][0] == "create"
    status = AISubscriptionService.get_status(company)
    assert status["status"] == "PENDIENTE"
    assert status["mercadopago_preapproval_id"] == "ai-pre-abandoned"
    assert _standard_snapshot(subscription)["status"] == SubscriptionService.STATE_ACTIVE


def test_double_click_ai_checkout_reuses_pending_preapproval(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    calls = _mock_preapproval(monkeypatch, created_id="ai-pre-double", init_point="https://mp.test/double")
    client = subscription_app.test_client()
    _login(client, user)

    first = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})
    second = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})

    assert "/admin/portal?" in first.headers["Location"]
    assert "/admin/portal?" in second.headers["Location"]
    assert "checkout=ai_created" in first.headers["Location"]
    assert "checkout=ai_created" in second.headers["Location"]
    assert [kind for kind, _ in calls] == ["create", "get"]
    assert AISubscriptionService.get_status(company)["status"] == "PENDIENTE"
    assert _standard_snapshot(subscription)["status"] == SubscriptionService.STATE_ACTIVE


def test_standard_active_ai_pending_different_plan_does_not_cancel_or_create(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "PENDIENTE", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre-pending"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    before = _standard_snapshot(subscription)
    calls = _mock_preapproval(monkeypatch, created_id="ai-pre-pending-change", init_point="https://mp.test/ai-pending-change")
    cancelled = []

    def cancel_preapproval(self, preapproval_id):
        cancelled.append(preapproval_id)
        return {"id": preapproval_id, "status": "canceled"}

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", cancel_preapproval)
    monkeypatch.setattr(AISubscriptionService, "_get_mp_preapproval", lambda company: {"id": "ai-pre", "status": "pending"})
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "negocio", "payment_method": "automatic"})

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/agentes-ia/planes")
    assert cancelled == []
    assert calls == []
    assert AISubscriptionService.get_status(company) == ai_before
    assert _standard_snapshot(subscription) == before


def test_standard_active_ai_cancelled_can_start_ai_again(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "CANCELADA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-old"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    calls = _mock_preapproval(monkeypatch, created_id="ai-pre-renew", init_point="https://mp.test/ai-renew")
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/checkout", data={"plan_code": "inicio", "payment_method": "automatic"})

    assert response.status_code == 302
    assert "/admin/portal?" in response.headers["Location"]
    assert "checkout=ai_created" in response.headers["Location"]
    assert calls[0][0] == "create"
    status = AISubscriptionService.get_status(company)
    assert status["status"] == "PENDIENTE"
    assert status["mercadopago_preapproval_id"] == "ai-pre-renew"
    assert _standard_snapshot(subscription) == before


def test_ai_management_does_not_modify_standard_subscription(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    monkeypatch.setattr(AISubscriptionService, "_get_mp_preapproval", lambda company: {"id": "ai-pre", "status": "authorized"})
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", lambda self, preapproval_id: {"id": preapproval_id, "status": "cancelled"})

    AISubscriptionService.cancel(company, admin_user_id=None, reason="tenant requested")

    assert AISubscriptionService.get_status(company)["status"] == "CANCELADA"
    assert _standard_snapshot(subscription) == before


def test_explicit_tenant_ai_cancel_does_not_modify_standard_subscription(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "PENDIENTE", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    cancelled = []

    def cancel_preapproval(self, preapproval_id):
        cancelled.append(preapproval_id)
        return {"id": preapproval_id, "status": "cancelled"}

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", cancel_preapproval)
    monkeypatch.setattr(AISubscriptionService, "_get_mp_preapproval", lambda company: {"id": "ai-pre", "status": "pending"})
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/cancel", data={"confirm_ai_cancel": "1"})

    assert response.status_code == 302
    assert cancelled == ["ai-pre"]
    assert AISubscriptionService.get_status(company)["status"] == "CANCELADA"
    assert _standard_snapshot(subscription) == before


def test_explicit_tenant_ai_cancel_requires_confirmation(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    before = _standard_snapshot(subscription)
    cancelled = []
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", lambda self, preapproval_id: cancelled.append(preapproval_id))
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/ai-agent/cancel", data={})

    assert response.status_code == 302
    assert cancelled == []
    assert AISubscriptionService.get_status(company) == ai_before
    assert _standard_snapshot(subscription) == before


def test_standard_cancel_does_not_modify_ai_subscription(subscription_app):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/cancel")

    assert response.status_code == 302
    db.session.refresh(subscription)
    assert subscription.cancel_at_period_end is True
    assert AISubscriptionService.get_status(company) == ai_before


def test_ai_checkout_action_does_not_modify_standard_subscription(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    captured = {}

    def create_qr_preference(self, **kwargs):
        captured.update(kwargs)
        return {"id": "ai-qr-pref-01", "init_point": "https://mp.test/ai-qr-01"}

    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.create_ai_subscription_qr_preference",
        create_qr_preference,
    )
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "vendedor", "payment_method": "qr"},
    )

    payment = Payment.query.filter_by(company_id=company.id, provider="mercadopago_ai_qr").one()
    assert response.status_code == 302
    assert f"ai_qr_payment_id={payment.id}" in response.headers["Location"]
    assert captured["plan_code"] == "vendedor"
    assert captured["amount"] == AISubscriptionService.plan_amount_ars("vendedor")
    assert payment.preference_id == "ai-qr-pref-01"
    assert payment.status == "pending"
    assert payment.payment_method == "mercadopago_ai_qr"
    assert AISubscriptionService.get_status(company)["status"] is None
    assert _standard_snapshot(subscription) == before


def test_cancel_ai_qr_checkout_does_not_change_either_subscription(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    draft = Payment(
        company_id=company.id,
        user_id=user.id,
        subscription_id=None,
        amount=AISubscriptionService.plan_amount_ars("inicio"),
        currency="ARS",
        status="pending",
        payment_method="mercadopago_ai_qr",
        provider="mercadopago_ai_qr",
        reference="ai-qr:test-cancel",
        external_reference=f"ai_subscription_qr:true|flow:ai_subscription_qr|company_id:{company.id}|plan_code:inicio|payment_record_id:999|user_id:{user.id}|nonce:cancel",
        payload_json='{"id":"ai-qr-pref-cancel","init_point":"https://mp.test/ai-qr-cancel"}',
        preference_id="ai-qr-pref-cancel",
    )
    db.session.add(draft)
    db.session.flush()
    ref_parts = draft.external_reference.replace("payment_record_id:999", f"payment_record_id:{draft.id}")
    draft.external_reference = ref_parts
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post(
        "/admin/subscription/ai-agent/qr/cancel",
        data={"payment_record_id": draft.id},
    )

    db.session.refresh(draft)
    assert response.status_code == 302
    assert draft.status == "cancelled"
    assert AISubscriptionService.get_status(company)["status"] is None
    assert _standard_snapshot(subscription) == before


def test_ai_qr_approved_webhook_activates_manual_plan_without_touching_standard(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    amount = AISubscriptionService.plan_amount_ars("inicio")
    draft = Payment(
        company_id=company.id,
        user_id=user.id,
        amount=amount,
        currency="ARS",
        status="pending",
        payment_method="mercadopago_ai_qr",
        provider="mercadopago_ai_qr",
        reference="ai-qr:test-webhook",
        payload_json='{"id":"ai-qr-pref-webhook","init_point":"https://mp.test/ai-qr-webhook"}',
        preference_id="ai-qr-pref-webhook",
    )
    db.session.add(draft)
    db.session.flush()
    draft.external_reference = (
        f"ai_subscription_qr:true|flow:ai_subscription_qr|company_id:{company.id}|"
        f"plan_code:inicio|payment_record_id:{draft.id}|user_id:{user.id}|nonce:webhook"
    )
    db.session.commit()
    payment_data = {
        "id": "mp-ai-qr-payment-01",
        "status": "approved",
        "external_reference": draft.external_reference,
        "metadata": {
            "flow": "ai_subscription_qr",
            "company_id": company.id,
            "plan_code": "inicio",
            "payment_record_id": draft.id,
            "user_id": user.id,
        },
        "transaction_amount": amount,
        "currency_id": "ARS",
        "date_approved": "2026-10-09T12:00:00Z",
        "date_last_updated": "2026-10-09T12:00:00Z",
    }
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_payment", lambda data_id: payment_data)

    result = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-ai-qr", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-ai-qr-01", "type": "payment", "data": {"id": "mp-ai-qr-payment-01"}},
    )

    status = AISubscriptionService.get_status(company)
    db.session.refresh(draft)
    assert result["status"] == "processed_ai_qr_subscription_payment"
    assert draft.status == "approved"
    assert status["status"] == "ACTIVA"
    assert status["origin"] == "MANUAL"
    assert status["checkout_method"] == "qr"
    assert status["mercadopago_preapproval_id"] is None
    assert status["last_payment_id"] == "mp-ai-qr-payment-01"
    assert status["ends_at"]
    assert _standard_snapshot(subscription) == before



def test_late_approved_webhook_refunds_terminal_ai_qr_checkout_without_activation(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    amount = AISubscriptionService.plan_amount_ars("inicio")
    draft = Payment(
        company_id=company.id,
        user_id=user.id,
        amount=amount,
        currency="ARS",
        status="refunded",
        payment_method="mercadopago_ai_qr",
        provider="mercadopago_ai_qr",
        reference="ai-qr:late-refund",
        preference_id="ai-qr-pref-late",
    )
    db.session.add(draft)
    db.session.flush()
    draft.external_reference = (
        f"ai_subscription_qr:true|flow:ai_subscription_qr|company_id:{company.id}|"
        f"plan_code:inicio|payment_record_id:{draft.id}|user_id:{user.id}|nonce:late"
    )
    db.session.commit()
    payment_data = {
        "id": "mp-ai-qr-late-approved",
        "status": "approved",
        "external_reference": draft.external_reference,
        "metadata": {
            "flow": "ai_subscription_qr",
            "company_id": company.id,
            "plan_code": "inicio",
            "payment_record_id": draft.id,
            "user_id": user.id,
        },
        "transaction_amount": amount,
        "currency_id": "ARS",
        "date_approved": "2026-10-09T12:00:00Z",
    }
    service = WebhookService()
    refunded = []
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_payment", lambda data_id: payment_data)
    monkeypatch.setattr(
        service.mp_service,
        "refund_payment",
        lambda payment_id: refunded.append(payment_id) or {"id": "refund-ai-qr-late", "status": "approved"},
    )

    result = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-ai-qr-late", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-ai-qr-late", "type": "payment", "data": {"id": "mp-ai-qr-late-approved"}},
    )

    db.session.refresh(draft)
    assert result["status"] == "cancelled_ai_qr_payment_refunded"
    assert refunded == ["mp-ai-qr-late-approved"]
    assert draft.status == "refunded"
    assert AISubscriptionService.get_status(company)["status"] is None
    assert _standard_snapshot(subscription) == before


def test_ai_webhook_updates_only_ai_subscription(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "PENDIENTE", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_preapproval", lambda data_id: {"id": "ai-pre", "status": "authorized", "next_payment_date": "2026-10-09T12:00:00Z", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"})

    result = service.process(db_session=db.session, headers={"x-request-id": "rq-ai", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-ai", "type": "subscription_preapproval", "data": {"id": "ai-pre"}})

    assert result["status"] == "processed_ai_subscription"
    assert AISubscriptionService.get_status(company)["status"] == "ACTIVA"
    assert _standard_snapshot(subscription) == before


def test_standard_webhook_updates_only_standard_subscription(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "PENDIENTE", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    SubscriptionService._set_metadata(subscription, {"mercadopago_preapproval_id": "standard-pre"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_preapproval", lambda data_id: {"id": "standard-pre", "status": "authorized", "next_payment_date": "2099-10-09T12:00:00Z", "external_reference": f"stockarmobile|flow:subscription_auto|company_id:{company.id}|subscription_id:{subscription.id}|nonce:def"})

    result = service.process(db_session=db.session, headers={"x-request-id": "rq-standard", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-standard", "type": "subscription_preapproval", "data": {"id": "standard-pre"}})

    db.session.refresh(subscription)
    assert result["status"] == "processed"
    assert result["subscription_id"] == subscription.id
    assert subscription.status == SubscriptionService.STATE_ACTIVE
    assert subscription.auto_renew is True
    assert AISubscriptionService.get_status(company) == ai_before


def test_standard_monthly_plan_change_switches_only_after_new_preapproval_authorized(subscription_app, monkeypatch):
    company, user, _, old_subscription = _tenant_with_standard_subscription()
    SubscriptionService._set_metadata(
        old_subscription,
        {
            "mercadopago_preapproval_id": "old-standard-preapproval",
            "mercadopago_status": "authorized",
            "payment_method": "mercadopago_subscription",
            "checkout_method": "automatic",
        },
    )
    new_plan = Plan(
        code="standard_monthly_switch_test",
        name="Standard Monthly Switch Test",
        price=2500,
        currency="ARS",
        duration_days=30,
        active=True,
    )
    db.session.add(new_plan)
    db.session.commit()

    result = SubscriptionService.run_command(
        db.session,
        SubscriptionService.ChangePlanCommand(
            company_id=company.id,
            plan_id=new_plan.id,
            actor_user_id=user.id,
            actor_role=user.role,
            origin="portal_confirm",
            idempotency_key="test-monthly-plan-switch",
        ),
    )
    new_subscription = db.session.get(Subscription, result.subscription_id)
    assert new_subscription is not None
    pending_metadata = SubscriptionService._metadata_dict(new_subscription)
    assert pending_metadata["pending_plan_change"] is True
    assert pending_metadata["previous_subscription_id"] == old_subscription.id
    SubscriptionService._set_metadata(
        new_subscription,
        {
            "mercadopago_preapproval_id": "new-standard-preapproval",
            "mercadopago_status": "pending",
            "payment_method": "mercadopago_subscription",
            "checkout_method": "automatic",
        },
    )
    db.session.commit()

    calls = []

    def get_preapproval(self, preapproval_id):
        calls.append(("get", preapproval_id))
        return {"id": preapproval_id, "status": "authorized"}

    def cancel_preapproval(self, preapproval_id):
        calls.append(("cancel", preapproval_id))
        return {"id": preapproval_id, "status": "cancelled"}

    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.get_preapproval", get_preapproval)
    monkeypatch.setattr("services.mercadopago_service.MercadoPagoService.cancel_preapproval", cancel_preapproval)

    from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

    synced = MercadoPagoSubscriptionService.sync_preapproval(
        db_session=db.session,
        preapproval={
            "id": "new-standard-preapproval",
            "status": "authorized",
            "next_payment_date": "2099-10-09T12:00:00Z",
        },
    )
    db.session.commit()
    db.session.refresh(old_subscription)
    db.session.refresh(new_subscription)

    new_metadata = SubscriptionService._metadata_dict(new_subscription)
    old_metadata = SubscriptionService._metadata_dict(old_subscription)
    assert synced is new_subscription
    assert calls == [("get", "old-standard-preapproval"), ("cancel", "old-standard-preapproval")]
    assert old_subscription.status == SubscriptionService.STATE_CANCELLED
    assert old_subscription.auto_renew is False
    assert old_subscription.renewal_enabled is False
    assert old_metadata["mercadopago_status"] == "cancelled"
    assert new_subscription.status == SubscriptionService.STATE_ACTIVE
    assert new_subscription.auto_renew is True
    assert new_subscription.renewal_enabled is True
    assert new_metadata["pending_plan_change"] is False
    assert new_metadata["replaced_subscription_id"] == old_subscription.id


def test_standard_qr_checkout_can_be_cancelled_without_cancelling_active_subscription(subscription_app):
    company, user, _, subscription = _tenant_with_standard_subscription()
    SubscriptionService._set_metadata(subscription, {"checkout_method": "qr"})
    from services.billing_notification_service import NotificationService

    NotificationService.record_event(
        db.session,
        company_id=company.id,
        subscription_id=subscription.id,
        event="checkout_preference_created",
        detail="Pending standard QR",
        source="mercadopago",
        status="pending",
        event_id="standard-qr-cancel",
        payload={"id": "standard-qr-cancel", "init_point": "https://mp.test/standard-qr-cancel"},
        user_id=user.id,
    )
    db.session.commit()

    client = subscription_app.test_client()
    _login(client, user)
    response = client.post(
        "/admin/subscription/checkout/cancel",
        data={"subscription_id": subscription.id},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "#payment-checkout" in response.headers["Location"]
    db.session.refresh(subscription)
    metadata = SubscriptionService._metadata_dict(subscription)
    assert subscription.status == SubscriptionService.STATE_ACTIVE
    assert metadata.get("checkout_method") is None
    assert metadata["checkout_cancelled"] is True
    assert _standard_snapshot(subscription)["status"] == SubscriptionService.STATE_ACTIVE


def test_pending_plan_change_checkout_can_be_cancelled_without_disabling_current_plan(subscription_app):
    company, user, current_plan, active_subscription = _tenant_with_standard_subscription()
    target_plan = Plan(code="premium_cancel_checkout", name="Premium", price=54999, currency="ARS", duration_days=30, active=True)
    db.session.add(target_plan)
    db.session.flush()

    result = SubscriptionService.run_command(
        db.session,
        SubscriptionService.ChangePlanCommand(
            company_id=company.id,
            plan_id=target_plan.id,
            actor_user_id=user.id,
            actor_role=user.role,
            origin="portal_confirm",
            idempotency_key="cancel-pending-plan-checkout",
        ),
    )
    pending = db.session.get(Subscription, result.subscription_id)
    assert pending.status == SubscriptionService.STATE_PENDING_PAYMENT
    assert SubscriptionService._metadata_dict(pending).get("pending_plan_change") is True
    db.session.commit()

    client = subscription_app.test_client()
    _login(client, user)
    response = client.post(
        "/admin/subscription/checkout/cancel",
        data={"subscription_id": pending.id},
        follow_redirects=False,
    )

    assert response.status_code == 302
    db.session.refresh(pending)
    db.session.refresh(active_subscription)
    db.session.refresh(company)
    metadata = SubscriptionService._metadata_dict(pending)
    assert pending.status == SubscriptionService.STATE_CANCELLED
    assert metadata["checkout_cancelled"] is True
    assert metadata["pending_plan_change"] is False
    assert active_subscription.id != pending.id
    assert active_subscription.status == SubscriptionService.STATE_ACTIVE
    assert company.active is True


def test_ai_pending_checkout_can_be_cancelled_from_checkout_without_affecting_standard(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "inicio",
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "mercadopago_preapproval_id": "ai-pre-cancel-checkout",
            "checkout_method": "qr",
        },
    )
    db.session.commit()

    monkeypatch.setattr(
        AISubscriptionService,
        "_get_mp_preapproval",
        lambda company: {"id": "ai-pre-cancel-checkout", "status": "cancelled"},
    )
    client = subscription_app.test_client()
    _login(client, user)
    response = client.post(
        "/admin/subscription/ai-agent/cancel",
        data={"confirm_ai_cancel": "1", "from_checkout": "1"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "#payment-checkout" in response.headers["Location"]
    assert AISubscriptionService.get_status(company)["status"] == "CANCELADA"
    assert _standard_snapshot(subscription) == before


def test_late_approved_superseded_checkout_is_refunded_without_disabling_company(subscription_app, monkeypatch):
    company, user, _, active_subscription = _tenant_with_standard_subscription()
    premium = Plan(code="premium_stale", name="Premium", price=54999, currency="ARS", duration_days=30, active=True)
    db.session.add(premium)
    db.session.flush()
    result = SubscriptionService.run_command(
        db.session,
        SubscriptionService.ChangePlanCommand(
            company_id=company.id,
            plan_id=premium.id,
            actor_user_id=user.id,
            actor_role=user.role,
            origin="portal_confirm",
            idempotency_key="stale-premium-checkout",
        ),
    )
    old_subscription = db.session.get(Subscription, result.subscription_id)
    SubscriptionService._close_for_change(
        old_subscription,
        now=stock_app.utcnow(),
        actor_user_id=user.id,
        origin="portal_confirm_replaced",
    )
    SubscriptionService._set_metadata(old_subscription, {"pending_plan_change": False, "checkout_superseded": True})
    company.active = True
    payment = Payment(
        payment_id="123456789",
        preference_id="old-premium-preference",
        external_reference=(
            f"company_id:{company.id}|plan_id:{premium.id}|subscription_id:{old_subscription.id}|"
            f"user_id:{user.id}|checkout_attempt:1"
        ),
        company_id=company.id,
        subscription_id=old_subscription.id,
        user_id=user.id,
        amount=54999,
        currency="ARS",
        status="pending",
        provider="mercadopago",
    )
    db.session.add(payment)
    db.session.commit()
    payment_data = {
        "id": payment.payment_id,
        "status": "approved",
        "external_reference": payment.external_reference,
        "transaction_amount": 54999,
        "currency_id": "ARS",
        "date_approved": "2026-10-07T20:00:00Z",
        "date_last_updated": "2026-10-07T20:00:00Z",
        "payment_method_id": "account_money",
        "order": {"id": payment.preference_id},
        "metadata": {"company_id": company.id, "plan_id": premium.id, "user_id": user.id},
    }
    service = WebhookService()
    refunds = []
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_payment", lambda payment_id, **kwargs: payment_data)
    monkeypatch.setattr(
        service.mp_service,
        "refund_payment",
        lambda payment_id: refunds.append(payment_id) or {"id": "refund-1", "status": "approved"},
    )

    response = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-stale", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-stale", "type": "payment", "data": {"id": payment.payment_id}},
    )

    db.session.refresh(payment)
    db.session.refresh(old_subscription)
    db.session.refresh(active_subscription)
    db.session.refresh(company)
    assert response["status"] == "stale_payment_refunded"
    assert refunds == [payment.payment_id]
    assert payment.status == "refunded"
    assert old_subscription.status == SubscriptionService.STATE_CANCELLED
    assert active_subscription.status == SubscriptionService.STATE_ACTIVE
    assert company.active is True


def test_standard_auto_subscription_checkout_works_when_ai_is_active(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    calls = []

    def create_standard_preapproval(*, db_session, company, subscription, plan, payer_email, notification_url, back_url):
        calls.append({
            "company_id": company.id,
            "subscription_id": subscription.id,
            "plan_id": plan.id,
            "payer_email": payer_email,
            "notification_url": notification_url,
            "back_url": back_url,
        })
        return {"id": "standard-pre", "init_point": "https://mp.test/standard", "status": "pending"}

    monkeypatch.setattr("services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create", create_standard_preapproval)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/mercadopago/create", data={"plan_id": subscription.plan_id})

    assert response.status_code == 302
    assert "checkout=created" in response.headers["Location"]
    assert "checkout_subscription_id=" in response.headers["Location"]
    assert calls == [{
        "company_id": company.id,
        "subscription_id": subscription.id,
        "plan_id": subscription.plan_id,
        "payer_email": user.email,
        "notification_url": calls[0]["notification_url"],
        "back_url": calls[0]["back_url"],
    }]
    assert AISubscriptionService.get_status(company) == ai_before


def test_standard_missing_ai_active_can_start_standard_checkout(subscription_app, monkeypatch):
    company, user, plan = _tenant_without_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))

    def create_standard_preapproval(*, db_session, company, subscription, plan, payer_email, notification_url, back_url):
        return {"id": "standard-pre", "init_point": "https://mp.test/standard", "status": "pending"}

    monkeypatch.setattr("services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create", create_standard_preapproval)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/subscription/mercadopago/create", data={"plan_id": plan.id})

    assert response.status_code == 302
    assert "checkout=created" in response.headers["Location"]
    assert "checkout_subscription_id=" in response.headers["Location"]
    assert Subscription.query.filter_by(company_id=company.id).count() == 1
    assert AISubscriptionService.get_status(company) == ai_before


def test_standard_auto_subscription_checkout_returns_json_redirect_for_ajax(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()

    def create_standard_preapproval(*, db_session, company, subscription, plan, payer_email, notification_url, back_url):
        return {"id": "standard-pre", "init_point": "https://mp.test/standard", "status": "pending"}

    monkeypatch.setattr("services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create", create_standard_preapproval)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post(
        "/admin/subscription/mercadopago/create",
        data={"plan_id": subscription.plan_id},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["redirect_url"] == "https://mp.test/standard"
    assert "/admin/portal?" in payload["return_url"]
    assert "checkout=created" in payload["return_url"]
    assert f"checkout_subscription_id={subscription.id}" in payload["return_url"]


def test_ai_auto_subscription_checkout_returns_json_redirect_for_ajax(subscription_app, monkeypatch):
    company, user, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "PENDIENTE", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre", "mercadopago_external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:ai-pre", "checkout_method": "automatic"})
    db.session.commit()
    _mock_preapproval(monkeypatch)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "inicio", "payment_method": "automatic"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["redirect_url"] == "https://mp.test/ai-pre"
    assert "/admin/portal?" in payload["return_url"]
    assert "checkout=ai_created" in payload["return_url"]
    assert "ai_preapproval_id=ai-pre" in payload["return_url"]
    assert _standard_snapshot(subscription)["status"] == SubscriptionService.STATE_ACTIVE


def test_ai_webhook_cancelled_updates_only_ai_subscription(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(subscription)
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_preapproval", lambda data_id: {"id": "ai-pre", "status": "cancelled", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"})

    result = service.process(db_session=db.session, headers={"x-request-id": "rq-ai-cancel", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-ai-cancel", "type": "subscription_preapproval", "data": {"id": "ai-pre"}})

    assert result["status"] == "processed_ai_subscription"
    assert AISubscriptionService.get_status(company)["status"] == "CANCELADA"
    assert _standard_snapshot(subscription) == before


def test_failed_ai_recurring_payment_does_not_cancel_ai_or_standard(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre"})
    db.session.commit()
    ai_before = deepcopy(AISubscriptionService.get_status(company))
    before = _standard_snapshot(subscription)
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_authorized_payment", lambda data_id: {"preapproval_id": "ai-pre", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc", "payment": {"id": "pay-ai-failed", "status": "rejected"}})

    result = service.process(db_session=db.session, headers={"x-request-id": "rq-ai-pay-failed", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-ai-pay-failed", "type": "subscription_authorized_payment", "data": {"id": "auth-pay-failed"}})

    assert result["status"] == "processed_ai_subscription_payment"
    assert result["payment_status"] == "rejected"
    status = AISubscriptionService.get_status(company)
    assert status["status"] == ai_before["status"] == "ACTIVA"
    assert status["plan_code"] == ai_before["plan_code"] == "inicio"
    assert status["last_payment_id"] == "pay-ai-failed"
    assert status["last_payment_status"] == "rejected"
    assert _standard_snapshot(subscription) == before


def test_ai_recurring_payment_authorized_renews_only_ai(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre", "ends_at": "2026-09-20T00:00:00"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_authorized_payment", lambda data_id: {"preapproval_id": "ai-pre", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc", "transaction_amount": 11385, "currency_id": "ARS", "debit_date": "2026-09-21T00:00:00Z", "payment": {"id": "pay-ai-ok", "status": "approved"}})
    monkeypatch.setattr(service.mp_service, "get_preapproval", lambda preapproval_id: {"id": "ai-pre", "status": "authorized", "next_payment_date": "2026-10-20T00:00:00Z", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc", "auto_recurring": {"transaction_amount": 11385, "currency_id": "ARS"}})

    result = service.process(db_session=db.session, headers={"x-request-id": "rq-ai-pay-ok", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-ai-pay-ok", "type": "subscription_authorized_payment", "data": {"id": "auth-pay-ok"}})

    status = AISubscriptionService.get_status(company)
    assert result["status"] == "processed_ai_subscription_payment"
    assert status["status"] == "ACTIVA"
    assert status["ends_at"].startswith("2026-10-20")
    assert status["last_payment_id"] == "pay-ai-ok"
    assert status["last_payment_status"] == "approved"
    payment = Payment.query.filter_by(payment_id="pay-ai-ok").one()
    assert payment.provider == "mercadopago_ai_subscription"
    assert payment.subscription_id is None
    assert payment.company_id == company.id
    assert _standard_snapshot(subscription) == before


def test_repeated_ai_authorized_payment_does_not_duplicate_payment_or_renewal(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    update_ai_preferences(company, ai_updates={"plan_code": "inicio", "status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_preapproval_id": "ai-pre", "ends_at": "2026-09-20T00:00:00"})
    db.session.commit()
    before = _standard_snapshot(subscription)
    get_preapproval_calls = []
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_authorized_payment", lambda data_id: {"preapproval_id": "ai-pre", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc", "transaction_amount": 13662, "currency_id": "ARS", "payment": {"id": "pay-ai-repeat", "status": "approved"}})

    def get_preapproval(preapproval_id):
        get_preapproval_calls.append(preapproval_id)
        return {"id": "ai-pre", "status": "authorized", "next_payment_date": "2026-10-20T00:00:00Z", "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc", "auto_recurring": {"transaction_amount": 13662, "currency_id": "ARS"}}

    monkeypatch.setattr(service.mp_service, "get_preapproval", get_preapproval)

    first = service.process(db_session=db.session, headers={"x-request-id": "rq-ai-repeat-1", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-ai-repeat-1", "type": "subscription_authorized_payment", "data": {"id": "auth-pay-repeat-1"}})
    db.session.commit()
    second = service.process(db_session=db.session, headers={"x-request-id": "rq-ai-repeat-2", "x-signature": "ts=1,v1=abc"}, payload={"id": "evt-ai-repeat-2", "type": "subscription_authorized_payment", "data": {"id": "auth-pay-repeat-2"}})

    assert first["status"] == "processed_ai_subscription_payment"
    assert second["status"] == "processed_ai_subscription_payment"
    assert Payment.query.filter_by(payment_id="pay-ai-repeat").count() == 1
    assert get_preapproval_calls == ["ai-pre"]
    assert AISubscriptionService.get_status(company)["ends_at"].startswith("2026-10-20")
    assert _standard_snapshot(subscription) == before


def test_ai_payments_do_not_appear_as_standard_payment_rows(subscription_app):
    company, user, _, subscription = _tenant_with_standard_subscription()
    db.session.add(Payment(payment_id="pay-ai-hidden", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc", company_id=company.id, subscription_id=None, amount=13662, currency="ARS", status="approved", payment_method="mercadopago_ai_subscription", reference="ai-pre", provider="mercadopago_ai_subscription"))
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/admin/portal")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Pago IA" in html
    assert "pay-ai-hidden" in html
    standard_history = html.split('id="historial-pagos"', 1)[1]
    assert "pay-ai-hidden" not in standard_history
    assert _standard_snapshot(subscription)["status"] == SubscriptionService.STATE_ACTIVE


def test_payment_flow_classifies_standard_ai_pos_ai_order_and_other(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    rows = [
        Payment(payment_id="standard", company_id=company.id, subscription_id=subscription.id, provider="mercadopago_subscription"),
        Payment(payment_id="ai", company_id=company.id, subscription_id=None, provider="mercadopago_ai_subscription", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"),
        Payment(payment_id="pos", company_id=company.id, subscription_id=None, provider="mercadopago_pos", external_reference=f"flow:pos_sale|company_id:{company.id}"),
        Payment(payment_id="ai-order", company_id=company.id, subscription_id=None, provider="mercadopago_ai_order", external_reference=f"flow:ai_order|company_id:{company.id}"),
        Payment(payment_id="other", company_id=company.id, subscription_id=None, provider="manual"),
    ]
    db.session.add_all(rows)
    db.session.flush()

    assert [payment_flow(row) for row in rows] == [FLOW_STANDARD, FLOW_AI_SUBSCRIPTION, FLOW_POS, FLOW_AI_ORDER, FLOW_OTHER]


def test_subscription_revenue_splits_standard_ai_and_total(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    db.session.add_all([
        Payment(payment_id="standard-ok", company_id=company.id, subscription_id=subscription.id, amount=1000, currency="ARS", status="approved", provider="mercadopago_subscription"),
        Payment(payment_id="ai-ok", company_id=company.id, subscription_id=None, amount=200, currency="ARS", status="approved", provider="mercadopago_ai_subscription", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"),
        Payment(payment_id="pos-ok", company_id=company.id, subscription_id=None, amount=500, currency="ARS", status="approved", provider="mercadopago_pos", external_reference=f"flow:pos_sale|company_id:{company.id}"),
    ])
    db.session.commit()

    standard_total = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)).filter(standard_subscription_payment_filter(Payment), Payment.status == "approved").scalar()
    ai_total = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)).filter(ai_subscription_payment_filter(Payment), Payment.status == "approved").scalar()
    revenue_total = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)).filter(subscription_revenue_payment_filter(Payment), Payment.status == "approved").scalar()

    assert float(standard_total or 0) == 1000.0
    assert float(ai_total or 0) == 200.0
    assert float(revenue_total or 0) == 1200.0


def test_standard_payment_pdf_rejects_ai_subscription_payment(subscription_app):
    company, user, _, _ = _tenant_with_standard_subscription()
    payment = Payment(payment_id="ai-pdf", company_id=company.id, subscription_id=None, amount=200, currency="ARS", status="approved", provider="mercadopago_ai_subscription", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc")
    db.session.add(payment)
    db.session.commit()
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get(f"/admin/subscription/payments/{payment.id}/pdf")

    assert response.status_code == 404


def test_superadmin_company_detail_separates_standard_and_ai_payments(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    superadmin = User(username="super_detail", email="super_detail@test.local", password_hash="x", role="superadmin", active=True)
    db.session.add_all([
        superadmin,
        Payment(payment_id="standard-detail", company_id=company.id, subscription_id=subscription.id, amount=1000, currency="ARS", status="approved", provider="mercadopago_subscription"),
        Payment(payment_id="ai-detail", company_id=company.id, subscription_id=None, amount=200, currency="ARS", status="approved", provider="mercadopago_ai_subscription", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"),
    ])
    db.session.commit()

    with subscription_app.test_request_context(f"/superadmin/companies/{company.id}"):
        login_user(superadmin)
        from saas import company_detail
        response = company_detail(company.id)
        html = response if isinstance(response, str) else response.get_data(as_text=True)

    assert "Pagos aprobados total" in html
    assert "Standard $1000.00" in html
    assert "IA $200.00" in html
    assert "Standard · standard-detail" in html
    assert "Suscripción IA · ai-detail" in html


def test_superadmin_billing_and_payments_show_payment_types(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    superadmin = User(username="super_payments", email="super_payments@test.local", password_hash="x", role="superadmin", active=True)
    db.session.add_all([
        superadmin,
        Payment(payment_id="standard-billing", company_id=company.id, subscription_id=subscription.id, amount=1000, currency="ARS", status="approved", provider="mercadopago_subscription"),
        Payment(payment_id="ai-billing", company_id=company.id, subscription_id=None, amount=200, currency="ARS", status="approved", provider="mercadopago_ai_subscription", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"),
    ])
    db.session.commit()

    with subscription_app.test_request_context("/superadmin/billing"):
        login_user(superadmin)
        from saas import billing
        response = billing()
        billing_html = response if isinstance(response, str) else response.get_data(as_text=True)
    with subscription_app.test_request_context("/superadmin/payments"):
        login_user(superadmin)
        from saas import payments_panel
        response = payments_panel()
        payments_html = response if isinstance(response, str) else response.get_data(as_text=True)

    assert "Standard $1000.00" in billing_html
    assert "IA $200.00" in billing_html
    assert "Suscripción IA" in billing_html
    assert "Suscripción IA" in payments_html
    assert "Standard" in payments_html


def test_superadmin_notifications_separate_standard_and_ai_payments(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    db.session.add_all([
        Payment(payment_id="standard-pending", company_id=company.id, subscription_id=subscription.id, amount=1000, currency="ARS", status="pending", provider="mercadopago_subscription"),
        Payment(payment_id="ai-approved", company_id=company.id, subscription_id=None, amount=200, currency="ARS", status="approved", provider="mercadopago_ai_subscription", external_reference=f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:abc"),
    ])
    db.session.commit()

    from services.notification_service import _build_superadmin_notifications
    items = _build_superadmin_notifications()
    payments_item = next(item for item in items if item["title"] == "Pagos")

    assert "1 pendientes (1 Standard · 0 IA)" in payments_item["body"]
    assert "1 aprobados hoy (0 Standard · 1 IA)" in payments_item["body"]


def test_superadmin_manual_activation_updates_only_ai(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    admin = User(username="super_ai", email="super_ai@test.local", role="superadmin", active=True)
    admin.set_password("admin123")
    db.session.add(admin)
    db.session.commit()
    before = _standard_snapshot(subscription)
    client = subscription_app.test_client()
    _login(client, admin)

    response = client.post(
        f"/superadmin/ai-subscriptions/{company.id}/action",
        data={"action": "assign_plan", "plan_code": "pro", "step_up_password": "admin123"},
    )

    assert response.status_code == 302
    status = AISubscriptionService.get_status(company)
    assert status["plan_code"] == "pro"
    assert status["status"] == "ACTIVA"
    assert status["origin"] == "MANUAL"
    assert _standard_snapshot(subscription) == before



def test_downgrade_business_to_entrepreneur_12999_creates_single_pending_checkout(subscription_app, monkeypatch):
    from services.billing_service import BillingService

    company = Company(name="Empresa Downgrade", active=True, contact_email="downgrade@test.local")
    db.session.add(company)
    db.session.flush()
    user = User(
        username="downgrade_admin",
        email="downgrade@test.local",
        password_hash="x",
        role="admin",
        active=True,
        company_id=company.id,
    )
    business = Plan(code="business", name="Business", price=29999, currency="ARS", duration_days=30, active=True)
    entrepreneur = Plan(code="entrepreneur", name="Entrepreneur", price=12999, currency="ARS", duration_days=30, active=True)
    db.session.add_all([user, business, entrepreneur])
    db.session.flush()
    current = Subscription(
        company_id=company.id,
        plan_id=business.id,
        status=SubscriptionService.STATE_ACTIVE,
        renewal_enabled=True,
        auto_renew=True,
    )
    db.session.add(current)
    db.session.commit()

    calls = []
    def fake_checkout(self, **kwargs):
        calls.append(kwargs)
        return {
            "subscription": kwargs["subscription"],
            "preference": {
                "id": "pref-downgrade-12999",
                "init_point": "https://mp.test/downgrade-12999",
            },
        }

    monkeypatch.setattr(BillingService, "create_checkout_for_plan", fake_checkout)

    client = subscription_app.test_client()
    _login(client, user)

    first = client.post("/admin/subscription/change", data={"plan_id": entrepreneur.id}, follow_redirects=False)
    second = client.post("/admin/subscription/change", data={"plan_id": entrepreneur.id}, follow_redirects=False)

    assert first.status_code == second.status_code == 302
    assert first.headers["Location"] == second.headers["Location"]
    assert "#payment-checkout" in first.headers["Location"]

    rows = Subscription.query.filter_by(company_id=company.id).order_by(Subscription.id.asc()).all()
    assert len(rows) == 2
    assert rows[0].plan_id == business.id
    assert rows[0].status == SubscriptionService.STATE_ACTIVE
    assert rows[1].plan_id == entrepreneur.id
    assert rows[1].status == SubscriptionService.STATE_PENDING_PAYMENT
    assert len(calls) == 2


def test_subscription_portal_has_one_real_payment_anchor():
    from pathlib import Path
    html = Path("templates/company_billing/portal.html").read_text(encoding="utf-8")
    assert html.count('<section id="payment-checkout"') == 1
    assert 'id="payment-checkout-status"' in html
    assert 'name="payment_method" value="qr"' in html
    assert 'Pagar con QR' in html
    assert 'Pago mensual con QR' in html
    assert 'El próximo ciclo no se cobra solo.' in html
    assert 'Cobro automático mensual' in html
    assert 'Cancelar checkout' in html
    assert 'company_billing.cancel_checkout' in html
    assert 'company_billing.cancel_ai_subscription' in html
    assert 'history.replaceState' in html
    # A returned QR must be near the top, not buried after pricing sections.
    assert html.index('<section id="payment-checkout"') < html.index('<section class="product-overview mb-5">')
    # The generic QR action must not offer charging the free Trial plan.
    assert "Elegí primero un plan pago en “StockArMobile” para pagar este ciclo con QR." in html
    assert "usage_snapshot.plan.code != 'trial'" in html



def test_subscription_portal_renders_after_checkout_with_usage_snapshot_dict(subscription_app):
    company, user, _, subscription = _tenant_with_standard_subscription()
    subscription.status = SubscriptionService.STATE_ACTIVE
    db.session.commit()

    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/admin/portal?checkout=created&checkout_subscription_id=" + str(subscription.id))
    assert response.status_code == 200
    assert "Mi Suscripción" in response.get_data(as_text=True)


def test_standard_authorized_payment_is_amount_checked_invoiced_and_idempotent(subscription_app, monkeypatch):
    from app import Invoice, utcnow

    company, user, plan, subscription = _tenant_with_standard_subscription()
    # The current catalog price has increased, but this existing MP contract
    # continues charging the amount that was agreed when it was authorized.
    plan.price = 1200
    external_reference = (
        f"stockarmobile|flow:subscription_auto|company_id:{company.id}|"
        f"subscription_id:{subscription.id}|nonce:standard-payment"
    )
    SubscriptionService._set_metadata(
        subscription,
        {
            "mercadopago_preapproval_id": "standard-pre-payment",
            "mercadopago_external_reference": external_reference,
        },
    )
    # A paid recurring webhook must not undo a SuperAdmin suspension.
    company.active = False
    db.session.commit()

    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    authorized = {
        "preapproval_id": "standard-pre-payment",
        "external_reference": external_reference,
        "transaction_amount": 1000,
        "currency_id": "ARS",
        "debit_date": utcnow().isoformat(),
        "payment": {"id": "pay-standard-authorized-once", "status": "approved"},
    }
    monkeypatch.setattr(service.mp_service, "get_authorized_payment", lambda _data_id: authorized)
    from datetime import timedelta
    provider_next_payment = (utcnow() + timedelta(days=30)).isoformat()
    monkeypatch.setattr(
        service.mp_service,
        "get_preapproval",
        lambda _preapproval_id: {
            "id": "standard-pre-payment",
            "status": "authorized",
            "next_payment_date": provider_next_payment,
            "external_reference": external_reference,
            "auto_recurring": {"transaction_amount": 1000, "currency_id": "ARS"},
        },
    )

    first = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-standard-authorized-1", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-standard-authorized-1", "type": "subscription_authorized_payment", "data": {"id": "auth-standard-1"}},
    )
    db.session.commit()
    first_due = subscription.next_billing_date

    second = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-standard-authorized-2", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-standard-authorized-2", "type": "subscription_authorized_payment", "data": {"id": "auth-standard-2"}},
    )
    db.session.commit()

    # The generic payment webhook can be delivered for the same MP charge as the
    # authorized-subscription-payment notification. It must converge on the same
    # renewal idempotency key instead of extending a second monthly period.
    monkeypatch.setattr(
        service.mp_service,
        "get_payment",
        lambda _payment_id, **_kwargs: {
            "id": "pay-standard-authorized-once",
            "status": "approved",
            "external_reference": external_reference,
            "metadata": {
                "flow": "subscription_auto",
                "company_id": company.id,
                "plan_id": plan.id,
                "user_id": user.id,
            },
            "transaction_amount": 1000,
            "currency_id": "ARS",
            "payment_method_id": "credit_card",
            "date_approved": authorized["debit_date"],
            "date_last_updated": authorized["debit_date"],
        },
    )
    cross_type = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-standard-generic-1", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-standard-generic-1", "type": "payment", "data": {"id": "pay-standard-authorized-once"}},
    )
    db.session.commit()

    assert cross_type["status"] == "processed"
    assert subscription.next_billing_date == first_due
    payment = Payment.query.filter_by(payment_id="pay-standard-authorized-once").one()
    invoice = Invoice.query.filter_by(reference="payment:pay-standard-authorized-once").one()
    assert first["status"] == second["status"] == "processed"
    assert first["payment_status"] == second["payment_status"] == "approved"
    assert Payment.query.filter_by(payment_id="pay-standard-authorized-once").count() == 1
    assert payment.provider == "mercadopago_subscription"
    assert payment.invoice_id == invoice.id
    assert subscription.next_billing_date == first_due
    assert subscription.renewal_enabled is True
    assert subscription.auto_renew is True
    assert company.active is False


def test_standard_authorized_payment_with_wrong_amount_never_renews(subscription_app, monkeypatch):
    company, _, _, subscription = _tenant_with_standard_subscription()
    external_reference = (
        f"stockarmobile|flow:subscription_auto|company_id:{company.id}|"
        f"subscription_id:{subscription.id}|nonce:wrong-amount"
    )
    SubscriptionService._set_metadata(
        subscription,
        {
            "mercadopago_preapproval_id": "standard-pre-wrong-amount",
            "mercadopago_external_reference": external_reference,
        },
    )
    db.session.commit()

    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(
        service.mp_service,
        "get_preapproval",
        lambda _preapproval_id: {
            "id": "standard-pre-wrong-amount",
            "status": "authorized",
            "external_reference": external_reference,
            "auto_recurring": {"transaction_amount": 1000, "currency_id": "ARS"},
        },
    )
    monkeypatch.setattr(
        service.mp_service,
        "get_authorized_payment",
        lambda _data_id: {
            "preapproval_id": "standard-pre-wrong-amount",
            "external_reference": external_reference,
            "transaction_amount": 1,
            "currency_id": "ARS",
            "payment": {"id": "pay-standard-wrong-amount", "status": "approved"},
        },
    )

    with pytest.raises(RuntimeError, match="importe"):
        service.process(
            db_session=db.session,
            headers={"x-request-id": "rq-standard-wrong-amount", "x-signature": "ts=1,v1=abc"},
            payload={"id": "evt-standard-wrong-amount", "type": "subscription_authorized_payment", "data": {"id": "auth-standard-wrong-amount"}},
        )

    assert subscription.next_billing_date is None
    assert Payment.query.filter_by(payment_id="pay-standard-wrong-amount").count() == 0


def test_one_time_qr_renewal_never_enables_automatic_billing(subscription_app):
    company, _, _, subscription = _tenant_with_standard_subscription()
    subscription.renewal_enabled = False
    subscription.auto_renew = False
    db.session.commit()

    SubscriptionService.run_command(
        db.session,
        SubscriptionService.RenewSubscriptionCommand(
            company_id=company.id,
            subscription_id=subscription.id,
            payment_status="approved",
            renewal_enabled=False,
            origin="webhook",
            idempotency_key="test-one-time-qr-no-auto-renew",
        ),
    )
    db.session.commit()

    db.session.refresh(subscription)
    assert subscription.status == SubscriptionService.STATE_ACTIVE
    assert subscription.renewal_enabled is False
    assert subscription.auto_renew is False
    assert subscription.cancel_at_period_end is False


def test_mercadopago_cancellation_preserves_remaining_paid_period(subscription_app):
    from datetime import timedelta
    from app import utcnow
    from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

    company, _, _, subscription = _tenant_with_standard_subscription()
    subscription.next_billing_date = utcnow() + timedelta(days=10)
    subscription.ends_at = subscription.next_billing_date
    external_reference = (
        f"stockarmobile|flow:subscription_auto|company_id:{company.id}|"
        f"subscription_id:{subscription.id}|nonce:cancel"
    )
    SubscriptionService._set_metadata(
        subscription,
        {
            "mercadopago_preapproval_id": "standard-pre-cancelled",
            "mercadopago_external_reference": external_reference,
        },
    )
    db.session.commit()

    synced = MercadoPagoSubscriptionService.sync_preapproval(
        db_session=db.session,
        preapproval={
            "id": "standard-pre-cancelled",
            "status": "cancelled",
            "external_reference": external_reference,
        },
    )
    db.session.commit()

    state = SubscriptionService.resolve_company_access_state(company, subscription=synced, now=utcnow())
    assert synced.status == SubscriptionService.STATE_ACTIVE
    assert synced.renewal_enabled is False
    assert synced.auto_renew is False
    assert synced.cancel_at_period_end is True
    assert state["can_access"] is True


def test_standard_qr_checkout_rejects_zero_price_before_calling_mercado_pago(subscription_app, monkeypatch):
    from services.billing_service import BillingService

    company, user, plan, subscription = _tenant_with_standard_subscription()
    plan.price = 0
    db.session.commit()
    calls = []
    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.create_checkout_preference",
        lambda self, **kwargs: calls.append(kwargs),
    )

    with pytest.raises(ValueError, match="plan pago"):
        BillingService().create_checkout_for_plan(
            db_session=db.session,
            company=company,
            plan=plan,
            user=user,
            subscription=subscription,
        )

    assert calls == []


def test_billing_reconciliation_flags_missing_invoice_and_legacy_qr_autorenew(subscription_app):
    from datetime import timedelta
    from app import utcnow
    from saas import _billing_reconciliation_snapshot

    company, user, _, subscription = _tenant_with_standard_subscription()
    SubscriptionService._set_metadata(subscription, {"checkout_method": "qr", "mercadopago_status": ""})
    payment = Payment(
        payment_id="pay-diagnostic-missing-invoice",
        external_reference="company_id:1|checkout_attempt:1",
        company_id=company.id,
        subscription_id=subscription.id,
        user_id=user.id,
        amount=1000,
        currency="ARS",
        status="approved",
        payment_method="mercadopago",
        provider="mercadopago",
    )
    db.session.add(payment)
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "inicio",
            "status": "ACTIVA",
            "origin": "MERCADO_PAGO",
            "checkout_method": "automatic",
            "mercadopago_status": "authorized",
            "mercadopago_preapproval_id": None,
        },
    )
    db.session.commit()

    issues = _billing_reconciliation_snapshot(now=utcnow())
    titles = {issue["title"] for issue in issues}

    assert "Pago aprobado sin factura" in titles
    assert "QR marcado como renovación automática" in titles
    assert "Suscripción IA autorizada sin contrato registrado" in titles

    # Older rows may lack checkout_method entirely; local Auto flags still must
    # never be treated as proof that Mercado Pago has an active contract. The
    # application enforces one subscription row per company, so use a separate
    # QA tenant to model this legacy state.
    from app import Company, Subscription
    legacy_company = Company(
        name="Legacy Auto Flag QA",
        active=True,
        preferences_json="{}",
    )
    db.session.add(legacy_company)
    db.session.flush()
    legacy = Subscription(
        company_id=legacy_company.id,
        plan_id=subscription.plan_id,
        status="active",
        start_date=utcnow() - timedelta(days=10),
        starts_at=utcnow() - timedelta(days=10),
        next_billing_date=utcnow() + timedelta(days=20),
        ends_at=utcnow() + timedelta(days=20),
        renewal_enabled=True,
        auto_renew=True,
        metadata_json="{}",
    )
    db.session.add(legacy)
    db.session.commit()
    legacy_titles = {
        issue["title"] for issue in _billing_reconciliation_snapshot(now=utcnow())
        if issue.get("subscription_id") == legacy.id
    }
    assert "Renovación automática sin contrato de Mercado Pago" in legacy_titles

    SubscriptionService._set_metadata(
        subscription,
        {
            "checkout_method": "automatic",
            "mercadopago_preapproval_id": "standard-preauthorized",
            "mercadopago_status": "authorized",
        },
    )
    subscription.renewal_enabled = False
    subscription.auto_renew = False
    db.session.commit()

    renewed_diagnostics = _billing_reconciliation_snapshot(now=utcnow())
    renewed_titles = {issue["title"] for issue in renewed_diagnostics}
    assert "Contrato mensual autorizado pero renovación local desactivada" in renewed_titles


def test_ai_cancelled_preapproval_preserves_paid_access_until_expiry(subscription_app):
    from datetime import timedelta
    from app import utcnow
    from services.ai_agent.usage_service import can_use_ai

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    paid_until = utcnow() + timedelta(days=10)
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "inicio",
            "status": "ACTIVA",
            "origin": "MERCADO_PAGO",
            "mercadopago_status": "authorized",
            "mercadopago_preapproval_id": "ai-pre-paid-through",
            "ends_at": paid_until.isoformat(),
        },
    )
    db.session.commit()

    synced_company = AISubscriptionService.sync_from_mercadopago(
        preapproval={
            "id": "ai-pre-paid-through",
            "status": "cancelled",
            "external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:paid-through",
        }
    )
    db.session.commit()

    snapshot = AISubscriptionService.get_status(synced_company)
    assert snapshot["status"] == "ACTIVA"
    assert snapshot["mercadopago_status"] == "cancelled"
    assert snapshot["ends_at"] == paid_until.isoformat()
    assert AISubscriptionService._ai_prefs(synced_company).get("mercadopago_access_preserved_until") == paid_until.isoformat()
    assert can_use_ai(synced_company, "asistente").allowed is True
    assert can_use_ai(synced_company, "asistente", now=paid_until + timedelta(seconds=1)).allowed is False
    assert can_use_ai(synced_company, "asistente", now=paid_until + timedelta(seconds=1)).reason.endswith("vencido. Contactá a soporte.")
    assert _standard_snapshot(standard_subscription)["status"] == SubscriptionService.STATE_ACTIVE


def test_approved_standard_qr_webhook_keeps_automatic_renewal_disabled(subscription_app, monkeypatch):
    from app import utcnow

    company, user, plan, subscription = _tenant_with_standard_subscription()
    old_contract_amount = float(plan.price)
    plan.price = 1200
    external_reference = (
        f"company_id:{company.id}|plan_id:{plan.id}|subscription_id:{subscription.id}|"
        f"user_id:{user.id}|checkout_attempt:qr"
    )
    subscription.external_reference = external_reference
    SubscriptionService._set_metadata(
        subscription,
        {"checkout_method": "qr", "checkout_cancelled": False},
    )
    db.session.add(
        PaymentHistory(
            company_id=company.id,
            subscription_id=subscription.id,
            event="checkout_preference_created",
            detail="Historic QR checkout created before the catalog price increase",
            source="mercadopago",
            status="pending",
            event_id="pref-standard-qr-old",
            payload_json=json.dumps({
                "id": "pref-standard-qr-old",
                "external_reference": external_reference,
                "items": [{
                    "unit_price": old_contract_amount,
                    "quantity": 1,
                    "currency_id": "ARS",
                }],
            }),
        )
    )
    db.session.commit()

    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(
        service.mp_service,
        "get_payment",
        lambda _payment_id: {
            "id": "pay-standard-qr-manual",
            "status": "approved",
            "date_last_updated": utcnow().isoformat(),
            "date_approved": utcnow().isoformat(),
            "transaction_amount": old_contract_amount,
            "currency_id": str(plan.currency or "ARS"),
            "payment_method_id": "visa",
            "external_reference": external_reference,
            "metadata": {
                "company_id": company.id,
                "subscription_id": subscription.id,
                "plan_id": plan.id,
                "user_id": user.id,
                "preference_id": "pref-standard-qr-old",
            },
        },
    )

    result = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-standard-qr-manual", "x-signature": "ts=1,v1=abc"},
        payload={"id": "evt-standard-qr-manual", "type": "payment", "data": {"id": "pay-standard-qr-manual"}},
    )
    db.session.commit()
    db.session.refresh(subscription)

    assert result["status"] == "processed"
    assert subscription.status == SubscriptionService.STATE_ACTIVE
    assert subscription.renewal_enabled is False
    assert subscription.auto_renew is False
    assert subscription.cancel_at_period_end is False



def test_standard_generic_checkout_rejects_trial_before_calling_mercadopago(subscription_app, monkeypatch):
    _, user, _, subscription = _tenant_with_standard_subscription()
    trial = Plan(code="trial", name="Trial", price=0, currency="ARS", duration_days=10, active=True)
    db.session.add(trial)
    db.session.flush()
    subscription.plan_id = trial.id
    db.session.commit()

    calls = []
    monkeypatch.setattr(
        "company_billing.BillingService.create_checkout_for_plan",
        lambda *args, **kwargs: calls.append("called"),
    )
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post("/admin/checkout", data={"plan_id": trial.id}, follow_redirects=True)

    assert response.status_code == 200
    assert "El plan de prueba no admite pagos".encode("utf-8") in response.data
    assert calls == []



def test_manual_ai_renewal_restores_expired_subscription_and_extends_expiry(subscription_app):
    from datetime import datetime

    from app import AuditLog

    company, user, _ = _tenant_without_standard_subscription()
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "pro",
            "status": "VENCIDA",
            "origin": "MANUAL",
            "starts_at": "2020-01-01T00:00:00",
            "ends_at": "2020-02-01T00:00:00",
            "granted_by_user_id": user.id,
        },
    )
    db.session.commit()

    before = datetime.fromisoformat("2020-02-01T00:00:00")
    result = AISubscriptionService.renew(company, admin_user_id=user.id, days="30")

    expiry = datetime.fromisoformat(result["ends_at"])
    now = datetime.utcnow()
    assert result["status"] == "ACTIVA"
    assert result["plan_code"] == "pro"
    assert result["origin"] == "MANUAL"
    assert expiry > now
    assert 29 <= (expiry - now).total_seconds() / 86400 <= 30.1
    assert expiry > before

    audit = AuditLog.query.filter_by(
        company_id=company.id,
        action="ai_subscription_renew",
        entity="company_ai_subscription",
    ).one()
    assert audit.user_id == user.id


def test_new_commercial_customer_is_provisioned_for_subscription_preapproval_webhook(subscription_app, monkeypatch):
    from app import SaaSCommercialCheckout, SaaSLead

    admin = User(
        username="commercial-test-admin",
        email="commercial-test-admin@example.com",
        password_hash="x",
        role="superadmin",
        active=True,
    )
    plan = Plan(
        code="commercial-auto-test",
        name="Commercial Auto Test",
        price=3500,
        currency="ARS",
        duration_days=30,
        active=True,
    )
    db.session.add_all([admin, plan])
    db.session.flush()

    lead = SaaSLead(
        company_name="Comercio Nuevo Mercado Pago",
        contact_name="Cliente de prueba",
        email="nuevo-cliente@example.com",
        whatsapp="5493624000000",
        status="propuesta",
        created_by_user_id=admin.id,
    )
    db.session.add(lead)
    db.session.flush()

    preapproval_id = "commercial-pre-activation-test"
    external_reference = (
        f"stockarmobile|flow:commercial_checkout|lead_id:{lead.id}|"
        f"plan_code:{plan.code}|checkout_id:{preapproval_id}|nonce:test"
    )
    checkout = SaaSCommercialCheckout(
        lead_id=lead.id,
        plan_id=plan.id,
        plan_code=plan.code,
        company_name="Comercio Nuevo Mercado Pago",
        payer_email="nuevo-cliente@example.com",
        phone="5493624000000",
        preapproval_id=preapproval_id,
        external_reference=external_reference,
        checkout_url="https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=commercial-pre-activation-test",
        status="pending",
    )
    db.session.add(checkout)
    db.session.commit()

    preapproval = {
        "id": preapproval_id,
        "status": "authorized",
        "external_reference": external_reference,
        "payer_email": "nuevo-cliente@example.com",
        "next_payment_date": "2099-11-12T00:00:00Z",
    }
    service = WebhookService()
    monkeypatch.setattr(service.mp_service, "validate_webhook_signature", lambda **kwargs: True)
    monkeypatch.setattr(service.mp_service, "get_preapproval", lambda data_id: preapproval)

    result = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-commercial-activation", "x-signature": "ts=1,v1=abc"},
        payload={
            "id": "evt-commercial-activation-01",
            "type": "subscription_preapproval",
            "data": {"id": preapproval_id},
        },
    )

    db.session.expire_all()
    checkout = db.session.get(SaaSCommercialCheckout, checkout.id)
    company = Company.query.filter_by(name="Comercio Nuevo Mercado Pago").one()
    user = User.query.filter_by(email="nuevo-cliente@example.com").one()
    subscription = Subscription.query.filter_by(company_id=company.id).one()

    assert result["status"] == "processed_commercial_checkout"
    assert result["checkout_status"] == "activated"
    assert result["company_id"] == company.id
    assert checkout.status == "activated"
    assert checkout.company_id == company.id
    assert checkout.user_id == user.id
    assert company.active is True
    assert user.company_id == company.id
    assert user.role == "admin"
    assert subscription.plan_id == plan.id
    assert subscription.status == SubscriptionService.STATE_ACTIVE
    assert subscription.renewal_enabled is True
    assert subscription.auto_renew is True
    assert subscription.mercadopago_subscription_id == preapproval_id

    # A second distinct notification for the same authorized contract must reuse
    # the same tenant/subscription instead of creating a duplicate account.
    duplicate_result = service.process(
        db_session=db.session,
        headers={"x-request-id": "rq-commercial-activation-retry", "x-signature": "ts=1,v1=abc"},
        payload={
            "id": "evt-commercial-activation-02",
            "type": "subscription_preapproval",
            "data": {"id": preapproval_id},
        },
    )
    db.session.expire_all()
    assert duplicate_result["status"] == "processed_commercial_checkout"
    assert Company.query.filter_by(name="Comercio Nuevo Mercado Pago").count() == 1
    assert Subscription.query.filter_by(company_id=company.id).count() == 1


def test_standard_automatic_checkout_recovers_from_legacy_null_command(subscription_app, monkeypatch):
    from app import SubscriptionCommandExecution, Subscription
    from services.mercadopago_service import MercadoPagoService

    company, user, _, current = _tenant_with_standard_subscription()
    target = Plan(
        code="business",
        name="Business",
        price=29999,
        currency="ARS",
        duration_days=30,
        active=True,
    )
    db.session.add(target)
    db.session.flush()

    # Older releases used a deterministic key. Its completed record can remain
    # after the referenced subscription was deleted and the FK became NULL.
    stale_key = f"mp-auto-plan:{company.id}:{current.id}:0:{target.id}:{user.id}"
    db.session.add(
        SubscriptionCommandExecution(
            command_name="ChangePlanCommand",
            command_key=stale_key,
            command_status="completed",
            company_id=company.id,
            subscription_id=None,
            actor_user_id=user.id,
            origin="mercadopago_subscription",
            payload_json="{}",
            result_json="{}",
        )
    )
    db.session.commit()

    calls = []
    external_references = {}

    def create_standard_preapproval(*, db_session, company, subscription, plan, payer_email, notification_url, back_url):
        calls.append({"company_id": company.id, "subscription_id": subscription.id, "plan_id": plan.id})
        external_reference = (
            f"stockarmobile|flow:subscription_auto|company_id:{company.id}|"
            f"subscription_id:{subscription.id}|nonce:standard-pre-recovered"
        )
        external_references["value"] = external_reference
        SubscriptionService._set_metadata(
            subscription,
            {
                "mercadopago_preapproval_id": "standard-pre-recovered",
                "mercadopago_external_reference": external_reference,
                "mercadopago_status": "pending",
                "checkout_method": "automatic",
                "checkout_cancelled": False,
                "pending_plan_change": True,
            },
        )
        return {
            "id": "standard-pre-recovered",
            "init_point": "https://mp.test/standard-recovered",
            "status": "pending",
            "external_reference": external_reference,
        }

    monkeypatch.setattr(
        "services.mercadopago_subscription_service.MercadoPagoSubscriptionService.create",
        create_standard_preapproval,
    )
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post(
        "/admin/subscription/mercadopago/create",
        data={"plan_id": target.id},
    )

    assert response.status_code == 302
    assert "checkout=created" in response.headers["Location"]
    assert "checkout_subscription_id=" in response.headers["Location"]
    assert "mp.test/standard-recovered" not in response.headers["Location"]
    assert len(calls) == 1
    assert current.status == SubscriptionService.STATE_ACTIVE
    pending = Subscription.query.filter_by(
        company_id=company.id,
        plan_id=target.id,
        status=SubscriptionService.STATE_PENDING_PAYMENT,
    ).one()
    assert calls[0]["subscription_id"] == pending.id
    new_execution = SubscriptionCommandExecution.query.filter(
        SubscriptionCommandExecution.company_id == company.id,
        SubscriptionCommandExecution.command_key != stale_key,
    ).one()
    assert new_execution.subscription_id == pending.id

    # The portal remains open and gives the user both "Abrir Mercado Pago"
    # and "Cancelar autorización mensual" actions instead of stranding them in MP.
    portal_url = response.headers["Location"].split("#", 1)[0]
    portal_response = client.get(portal_url)
    assert portal_response.status_code == 200
    assert b"Abrir Mercado Pago" in portal_response.data
    assert "Cancelar autorización mensual".encode("utf-8") in portal_response.data
    assert b"https://mp.test/standard-recovered" in portal_response.data

    cancelled = []

    def get_preapproval(self, preapproval_id):
        return {
            "id": preapproval_id,
            "status": "pending",
            "external_reference": external_references["value"],
        }

    def cancel_preapproval(self, preapproval_id):
        cancelled.append(preapproval_id)
        return {"id": preapproval_id, "status": "cancelled"}

    monkeypatch.setattr(MercadoPagoService, "get_preapproval", get_preapproval)
    monkeypatch.setattr(MercadoPagoService, "cancel_preapproval", cancel_preapproval)
    cancel_response = client.post(
        "/admin/subscription/checkout/cancel",
        data={"subscription_id": pending.id},
        follow_redirects=True,
    )
    assert cancel_response.status_code == 200
    assert cancelled == ["standard-pre-recovered"]

    db.session.refresh(current)
    db.session.refresh(pending)
    assert current.status == SubscriptionService.STATE_ACTIVE
    assert current.plan_id != target.id
    assert pending.status == SubscriptionService.STATE_CANCELLED
    assert SubscriptionService._metadata_dict(pending)["checkout_cancelled"] is True

def test_standard_qr_checkout_recovers_from_legacy_null_command(subscription_app, monkeypatch):
    from app import SubscriptionCommandExecution
    from services.billing_service import BillingService

    company, user, _, current = _tenant_with_standard_subscription()
    target = Plan(
        code="business",
        name="Business",
        price=29999,
        currency="ARS",
        duration_days=30,
        active=True,
    )
    db.session.add(target)
    db.session.flush()

    stale_key = f"portal-change:{company.id}:{current.id}:0:{target.id}:{user.id}"
    db.session.add(
        SubscriptionCommandExecution(
            command_name="ChangePlanCommand",
            command_key=stale_key,
            command_status="completed",
            company_id=company.id,
            subscription_id=None,
            actor_user_id=user.id,
            origin="portal_confirm",
            payload_json="{}",
            result_json="{}",
        )
    )
    db.session.commit()

    calls = []

    def fake_checkout(self, **kwargs):
        calls.append(kwargs)
        return {
            "subscription": kwargs["subscription"],
            "preference": {
                "id": "pref-stale-command-recovered",
                "init_point": "https://mp.test/qr-recovered",
            },
        }

    monkeypatch.setattr(BillingService, "create_checkout_for_plan", fake_checkout)
    client = subscription_app.test_client()
    _login(client, user)

    response = client.post(
        "/admin/subscription/change",
        data={"plan_id": target.id},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "#payment-checkout" in response.headers["Location"]
    assert len(calls) == 1
    assert current.status == SubscriptionService.STATE_ACTIVE
    pending = Subscription.query.filter_by(
        company_id=company.id,
        plan_id=target.id,
        status=SubscriptionService.STATE_PENDING_PAYMENT,
    ).one()
    assert calls[0]["subscription"].id == pending.id
    new_execution = SubscriptionCommandExecution.query.filter(
        SubscriptionCommandExecution.company_id == company.id,
        SubscriptionCommandExecution.command_key != stale_key,
    ).one()
    assert new_execution.subscription_id == pending.id



def test_superadmin_can_end_ai_access_immediately_after_mp_renewal_cancel(subscription_app, monkeypatch):
    from datetime import timedelta
    from services.ai_agent.usage_service import can_use_ai
    from stockarmobile.helpers.dates import utcnow_naive

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(standard_subscription)
    paid_until = (utcnow_naive() + timedelta(days=10)).isoformat()
    update_ai_preferences(company, ai_updates={
        "plan_code": "pro",
        "status": "ACTIVA",
        "origin": "MERCADO_PAGO",
        "mercadopago_preapproval_id": "ai-pre-ended-now",
        "mercadopago_external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:pro|nonce:end-now",
        "mercadopago_status": "cancelled",
        "mercadopago_access_preserved_until": paid_until,
        "mercadopago_access_preserved_reason": "renewal_cancelled",
        "starts_at": utcnow_naive().isoformat(),
        "ends_at": paid_until,
    })
    db.session.commit()

    monkeypatch.setattr(
        AISubscriptionService,
        "_get_mp_preapproval",
        lambda company: {"id": "ai-pre-ended-now", "status": "cancelled"},
    )

    result = AISubscriptionService.end_access_now(
        company,
        admin_user_id=None,
        reason="QA: retirar acceso inmediatamente",
    )

    assert result["status"] == "CANCELADA"
    assert result["origin"] == "MANUAL"
    assert result["mercadopago_preapproval_id"] is None
    ai = AISubscriptionService._ai_prefs(company)
    assert ai["mercadopago_previous_preapproval_id"] == "ai-pre-ended-now"
    assert ai["mercadopago_access_preserved_until"] is None
    assert can_use_ai(company, "asistente").allowed is False
    assert _standard_snapshot(standard_subscription) == before


def test_superadmin_can_grant_manual_trial_after_terminal_mp_preapproval(subscription_app, monkeypatch):
    from datetime import datetime, timedelta
    from stockarmobile.helpers.dates import utcnow_naive

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(standard_subscription)
    now = utcnow_naive()
    ends_at = (now + timedelta(days=30)).isoformat()
    update_ai_preferences(company, ai_updates={
        "plan_code": "pro",
        "status": "ACTIVA",
        "origin": "MERCADO_PAGO",
        "mercadopago_preapproval_id": "ai-pre-trial-takeover",
        "mercadopago_external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:pro|nonce:trial-takeover",
        "mercadopago_status": "cancelled",
        "mercadopago_access_preserved_until": ends_at,
        "mercadopago_access_preserved_reason": "renewal_cancelled",
        "starts_at": now.isoformat(),
        "ends_at": ends_at,
    })
    db.session.commit()
    verified = []

    def get_terminal_preapproval(company):
        verified.append(company.id)
        return {"id": "ai-pre-trial-takeover", "status": "cancelled"}

    monkeypatch.setattr(AISubscriptionService, "_get_mp_preapproval", get_terminal_preapproval)

    result = AISubscriptionService.grant_trial(
        company,
        plan_code="pro",
        days=14,
        admin_user_id=None,
        reason="Prueba comercial QA",
    )

    assert verified == [company.id]
    assert result["status"] == "TRIAL"
    assert result["origin"] == "MANUAL"
    ai = AISubscriptionService._ai_prefs(company)
    assert ai["mercadopago_preapproval_id"] is None
    assert ai["mercadopago_previous_preapproval_id"] == "ai-pre-trial-takeover"
    assert ai["mercadopago_access_preserved_until"] is None
    trial_end = datetime.fromisoformat(result["ends_at"])
    assert trial_end > now + timedelta(days=29)  # no se recorta acceso ya pagado
    assert _standard_snapshot(standard_subscription) == before


def test_superadmin_ai_detail_shows_immediate_end_and_manual_trial_for_cancelled_mp(subscription_app, monkeypatch):
    from datetime import timedelta
    from stockarmobile.helpers.dates import utcnow_naive

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    admin = User(username="super_ai_cancelled_mp", email="super_ai_cancelled_mp@test.local", role="superadmin", active=True)
    admin.set_password("admin123")
    db.session.add(admin)
    now = utcnow_naive()
    ends_at = (now + timedelta(days=2)).isoformat()
    update_ai_preferences(company, ai_updates={
        "plan_code": "pro",
        "status": "ACTIVA",
        "origin": "MERCADO_PAGO",
        "mercadopago_preapproval_id": "ai-pre-detail-cancelled",
        "mercadopago_external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:pro|nonce:detail-cancelled",
        "mercadopago_status": "cancelled",
        "mercadopago_access_preserved_until": ends_at,
        "starts_at": now.isoformat(),
        "ends_at": ends_at,
    })
    db.session.commit()
    before = _standard_snapshot(standard_subscription)
    client = subscription_app.test_client()
    _login(client, admin)
    monkeypatch.setattr("saas._superadmin_step_up_is_valid", lambda: True)

    response = client.get(f"/superadmin/ai-subscriptions/{company.id}")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "Renovación cancelada." in html
    assert "Finalizar acceso IA ahora" in html
    assert "Dar prueba de IA" in html
    # Once step-up is valid, do not clutter every action with duplicate password prompts.
    assert 'name="step_up_password"' not in html
    assert _standard_snapshot(standard_subscription) == before


def test_superadmin_ai_cancel_action_terminates_manual_trial_only(subscription_app):
    from datetime import timedelta
    from stockarmobile.helpers.dates import utcnow_naive

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    admin = User(username="super_ai_trial_cancel", email="super_ai_trial_cancel@test.local", role="superadmin", active=True)
    admin.set_password("admin123")
    db.session.add(admin)
    update_ai_preferences(company, ai_updates={
        "plan_code": "pro",
        "status": "TRIAL",
        "origin": "MANUAL",
        "starts_at": utcnow_naive().isoformat(),
        "ends_at": (utcnow_naive() + timedelta(days=14)).isoformat(),
        "trial_reason": "QA test",
    })
    db.session.commit()
    before = _standard_snapshot(standard_subscription)
    client = subscription_app.test_client()
    _login(client, admin)

    response = client.post(
        f"/superadmin/ai-subscriptions/{company.id}/action",
        data={
            "action": "cancel",
            "step_up_password": "admin123",
            "reason": "Cancelar prueba QA",
            "next": f"/superadmin/ai-subscriptions/{company.id}",
        },
    )

    assert response.status_code == 302
    status = AISubscriptionService.get_status(company)
    assert status["status"] == "CANCELADA"
    assert status["origin"] == "MANUAL"
    assert _standard_snapshot(standard_subscription) == before


def test_superadmin_end_access_cancels_live_mp_preapproval_before_local_revocation(subscription_app, monkeypatch):
    from datetime import timedelta
    from stockarmobile.helpers.dates import utcnow_naive

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    before = _standard_snapshot(standard_subscription)
    ends_at = (utcnow_naive() + timedelta(days=10)).isoformat()
    update_ai_preferences(company, ai_updates={
        "plan_code": "pro",
        "status": "ACTIVA",
        "origin": "MERCADO_PAGO",
        "mercadopago_preapproval_id": "ai-pre-live-end",
        "mercadopago_external_reference": f"ai_subscription:true|company_id:{company.id}|plan_code:pro|nonce:live-end",
        "mercadopago_status": "authorized",
        "starts_at": utcnow_naive().isoformat(),
        "ends_at": ends_at,
    })
    db.session.commit()
    calls = []

    class FakeMercadoPago:
        def cancel_preapproval(self, preapproval_id):
            calls.append(preapproval_id)
            return {"id": preapproval_id, "status": "cancelled"}

    monkeypatch.setattr(
        AISubscriptionService,
        "_get_mp_preapproval",
        lambda company: {"id": "ai-pre-live-end", "status": "authorized"},
    )
    monkeypatch.setattr(
        AISubscriptionService,
        "_mp_service",
        staticmethod(lambda: FakeMercadoPago()),
    )

    result = AISubscriptionService.end_access_now(
        company,
        admin_user_id=None,
        reason="QA: baja inmediata",
    )

    assert calls == ["ai-pre-live-end"]
    assert result["status"] == "CANCELADA"
    assert result["origin"] == "MANUAL"
    assert result["mercadopago_preapproval_id"] is None
    assert AISubscriptionService._ai_prefs(company)["mercadopago_previous_preapproval_id"] == "ai-pre-live-end"
    assert _standard_snapshot(standard_subscription) == before


def test_standard_monthly_checkout_recovers_from_persisted_state_without_session(subscription_app, monkeypatch):
    from services.mercadopago_service import MercadoPagoService

    company, user, _, subscription = _tenant_with_standard_subscription()
    external_reference = (
        f"stockarmobile|flow:subscription_auto|company_id:{company.id}|"
        f"subscription_id:{subscription.id}|nonce:persisted-preview"
    )
    SubscriptionService._set_metadata(
        subscription,
        {
            "mercadopago_preapproval_id": "standard-persisted-preapproval",
            "mercadopago_external_reference": external_reference,
            "mercadopago_status": "pending",
            "checkout_method": "automatic",
            "checkout_cancelled": False,
            "pending_plan_change": False,
        },
    )
    db.session.commit()

    def get_preapproval(self, preapproval_id):
        assert preapproval_id == "standard-persisted-preapproval"
        return {
            "id": preapproval_id,
            "status": "pending",
            "external_reference": external_reference,
            "init_point": "https://mp.test/standard-persisted",
        }

    monkeypatch.setattr(MercadoPagoService, "get_preapproval", get_preapproval)
    client = subscription_app.test_client()
    _login(client, user)
    with client.session_transaction() as remembered:
        remembered.pop("standard_auto_checkout_preview", None)

    response = client.get("/admin/portal")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "CHECKOUT LISTO" in html
    assert "Abrir Mercado Pago" in html
    assert "https://mp.test/standard-persisted" in html
    assert "Cancelar autorización mensual" in html


def test_cancel_standard_same_plan_monthly_checkout_restores_previous_renewal_flags(subscription_app, monkeypatch):
    from services.mercadopago_service import MercadoPagoService

    company, user, _, subscription = _tenant_with_standard_subscription()
    subscription.renewal_enabled = True
    subscription.auto_renew = False
    subscription.cancel_at_period_end = True
    external_reference = (
        f"stockarmobile|flow:subscription_auto|company_id:{company.id}|"
        f"subscription_id:{subscription.id}|nonce:cancel-same-plan"
    )
    SubscriptionService._set_metadata(
        subscription,
        {
            "mercadopago_preapproval_id": "standard-same-plan-preapproval",
            "mercadopago_external_reference": external_reference,
            "mercadopago_status": "pending",
            "checkout_method": "automatic",
            "checkout_cancelled": False,
            "pending_plan_change": False,
            "checkout_previous_renewal_enabled": True,
            "checkout_previous_auto_renew": False,
            "checkout_previous_cancel_at_period_end": True,
        },
    )
    db.session.commit()

    def get_preapproval(self, preapproval_id):
        return {
            "id": preapproval_id,
            "status": "pending",
            "external_reference": external_reference,
        }

    def cancel_preapproval(self, preapproval_id):
        return {"id": preapproval_id, "status": "cancelled"}

    monkeypatch.setattr(MercadoPagoService, "get_preapproval", get_preapproval)
    monkeypatch.setattr(MercadoPagoService, "cancel_preapproval", cancel_preapproval)

    client = subscription_app.test_client()
    _login(client, user)
    response = client.post(
        "/admin/subscription/checkout/cancel",
        data={"subscription_id": subscription.id},
        follow_redirects=False,
    )

    assert response.status_code == 302
    db.session.refresh(subscription)
    metadata = SubscriptionService._metadata_dict(subscription)
    assert subscription.status == SubscriptionService.STATE_ACTIVE
    assert subscription.renewal_enabled is True
    assert subscription.auto_renew is False
    assert subscription.cancel_at_period_end is True
    assert metadata["checkout_cancelled"] is True
    assert metadata["checkout_previous_renewal_enabled"] is None
    assert metadata["checkout_previous_auto_renew"] is None
    assert metadata["checkout_previous_cancel_at_period_end"] is None


def test_ai_monthly_checkout_recovers_from_server_state_after_session_is_lost(subscription_app, monkeypatch):
    from services.mercadopago_service import MercadoPagoService

    company, user, _, standard_subscription = _tenant_with_standard_subscription()
    before_standard = _standard_snapshot(standard_subscription)
    external_reference = (
        f"ai_subscription:true|company_id:{company.id}|plan_code:vendedor|nonce:recover-session"
    )
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "vendedor",
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "mercadopago_preapproval_id": "ai-pre-session-recovery",
            "mercadopago_external_reference": external_reference,
            "mercadopago_status": "pending",
            "checkout_method": "automatic",
            "mercadopago_payer_email": user.email,
        },
    )
    db.session.commit()

    monkeypatch.setattr(
        MercadoPagoService,
        "get_preapproval",
        lambda self, preapproval_id: {
            "id": preapproval_id,
            "status": "pending",
            "external_reference": external_reference,
            "init_point": "https://mp.test/ai-session-recovered",
            "auto_recurring": {"transaction_amount": AISubscriptionService.plan_amount_ars("vendedor")},
        },
    )
    client = subscription_app.test_client()
    _login(client, user)
    with client.session_transaction() as stored:
        stored.pop("ai_auto_checkout_preview", None)
        stored.pop("mp_checkout_preview", None)

    response = client.get("/admin/portal")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "CHECKOUT LISTO" in html
    assert "Abrir Mercado Pago" in html
    assert "https://mp.test/ai-session-recovered" in html
    assert "Cancelar autorización mensual" in html
    assert _standard_snapshot(standard_subscription) == before_standard


def test_ai_monthly_checkout_cancel_restores_manual_trial_without_touching_standard(subscription_app, monkeypatch):
    from app import db
    from datetime import timedelta
    from services.mercadopago_service import MercadoPagoService
    from stockarmobile.helpers.dates import utcnow_naive

    company, user, _, standard_subscription = _tenant_with_standard_subscription()
    before_standard = _standard_snapshot(standard_subscription)
    now = utcnow_naive()
    trial_ends = (now + timedelta(days=14)).isoformat()
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "inicio",
            "status": "TRIAL",
            "origin": "MANUAL",
            "starts_at": now.isoformat(),
            "ends_at": trial_ends,
            "granted_by_user_id": user.id,
            "trial_reason": "Trial comercial previo",
            "mercadopago_preapproval_id": None,
            "mercadopago_external_reference": None,
            "mercadopago_status": None,
            "checkout_method": None,
        },
    )
    db.session.commit()
    created = {}

    def create_preapproval(self, **kwargs):
        created["reference"] = kwargs["external_reference"]
        created["amount"] = float(kwargs["amount"])
        return {
            "id": "ai-pre-cancel-trial",
            "status": "pending",
            "init_point": "https://mp.test/ai-cancel-trial",
            "auto_recurring": {"transaction_amount": created["amount"]},
        }

    def get_preapproval(self, preapproval_id):
        return {
            "id": preapproval_id,
            "status": "pending",
            "external_reference": created["reference"],
            "init_point": "https://mp.test/ai-cancel-trial",
            "auto_recurring": {"transaction_amount": created["amount"]},
        }

    def cancel_preapproval(self, preapproval_id):
        assert preapproval_id == "ai-pre-cancel-trial"
        return {"id": preapproval_id, "status": "cancelled"}

    monkeypatch.setattr(MercadoPagoService, "create_preapproval", create_preapproval)
    monkeypatch.setattr(MercadoPagoService, "get_preapproval", get_preapproval)
    monkeypatch.setattr(MercadoPagoService, "cancel_preapproval", cancel_preapproval)

    client = subscription_app.test_client()
    _login(client, user)
    created_response = client.post(
        "/admin/subscription/ai-agent/checkout",
        data={"plan_code": "vendedor", "payment_method": "automatic"},
    )
    assert created_response.status_code == 302
    assert "checkout=ai_created" in created_response.headers["Location"]

    portal = client.get(created_response.headers["Location"])
    portal_html = portal.get_data(as_text=True)
    assert portal.status_code == 200
    assert "Cancelar autorización mensual" in portal_html
    pending_ai = AISubscriptionService.get_status(company)
    assert pending_ai["status"] == "PENDIENTE"
    assert pending_ai["plan_code"] == "vendedor"
    assert isinstance(AISubscriptionService._ai_prefs(company).get("checkout_previous_ai_subscription"), dict)

    cancelled = client.post(
        "/admin/subscription/ai-agent/cancel",
        data={"confirm_ai_cancel": "1", "from_checkout": "1"},
        follow_redirects=False,
    )
    assert cancelled.status_code == 302
    restored = AISubscriptionService.get_status(company)
    stored_ai = AISubscriptionService._ai_prefs(company)
    assert restored["status"] == "TRIAL"
    assert restored["origin"] == "MANUAL"
    assert restored["plan_code"] == "inicio"
    assert restored["trial_reason"] == "Trial comercial previo"
    assert restored["ends_at"] == trial_ends
    assert restored["mercadopago_preapproval_id"] is None
    assert stored_ai["checkout_previous_ai_subscription"] is None
    assert stored_ai["mercadopago_cancelled_preapproval_id"] == "ai-pre-cancel-trial"
    assert _standard_snapshot(standard_subscription) == before_standard


def test_ai_authorized_return_clears_pending_checkout_card(subscription_app, monkeypatch):
    from app import db
    from services.mercadopago_service import MercadoPagoService

    company, user, _, standard_subscription = _tenant_with_standard_subscription()
    before_standard = _standard_snapshot(standard_subscription)
    external_reference = (
        f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:return-authorized"
    )
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "inicio",
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "mercadopago_preapproval_id": "ai-pre-return-authorized",
            "mercadopago_external_reference": external_reference,
            "mercadopago_status": "pending",
            "checkout_method": "automatic",
            "ends_at": None,
        },
    )
    db.session.commit()
    monkeypatch.setattr(
        MercadoPagoService,
        "get_preapproval",
        lambda self, preapproval_id: {
            "id": preapproval_id,
            "status": "authorized",
            "external_reference": external_reference,
            "next_payment_date": "2026-11-14T00:00:00Z",
        },
    )
    client = subscription_app.test_client()
    _login(client, user)

    response = client.get("/admin/portal?mp_subscription_return=ai")
    html = response.get_data(as_text=True)
    status = AISubscriptionService.get_status(company)

    assert response.status_code == 200
    assert status["status"] == "ACTIVA"
    assert status["mercadopago_status"] == "authorized"
    assert AISubscriptionService._ai_prefs(company)["checkout_previous_ai_subscription"] is None
    assert "CHECKOUT LISTO" not in html
    assert _standard_snapshot(standard_subscription) == before_standard



def test_ai_terminal_preapproval_webhook_restores_pre_checkout_trial(subscription_app):
    from app import db
    from datetime import timedelta
    from stockarmobile.helpers.dates import utcnow_naive

    company, _, _, standard_subscription = _tenant_with_standard_subscription()
    before_standard = _standard_snapshot(standard_subscription)
    now = utcnow_naive()
    trial_ends = (now + timedelta(days=9)).isoformat()
    external_reference = (
        f"ai_subscription:true|company_id:{company.id}|plan_code:inicio|nonce:webhook-cancel-restore"
    )
    previous_ai = {
        "plan_code": "inicio",
        "status": "TRIAL",
        "origin": "MANUAL",
        "starts_at": now.isoformat(),
        "ends_at": trial_ends,
        "trial_reason": "Trial manual anterior",
        "granted_by_user_id": None,
        "manual_reason": None,
        "mercadopago_preapproval_id": None,
        "mercadopago_external_reference": None,
        "mercadopago_payer_email": None,
        "mercadopago_status": None,
        "checkout_method": None,
        "auto_renew": False,
        "last_payment_id": None,
        "last_payment_status": None,
        "last_payment_at": None,
        "last_payment_amount": None,
        "last_payment_currency": None,
    }
    update_ai_preferences(
        company,
        ai_updates={
            "plan_code": "vendedor",
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "starts_at": now.isoformat(),
            "ends_at": trial_ends,
            "mercadopago_preapproval_id": "ai-pre-webhook-restore",
            "mercadopago_external_reference": external_reference,
            "mercadopago_status": "pending",
            "checkout_method": "automatic",
            "checkout_previous_ai_subscription": previous_ai,
        },
    )
    db.session.commit()

    synced = AISubscriptionService.sync_from_mercadopago(
        preapproval={
            "id": "ai-pre-webhook-restore",
            "status": "cancelled",
            "external_reference": external_reference,
        }
    )
    status = AISubscriptionService.get_status(company)
    stored = AISubscriptionService._ai_prefs(company)

    assert synced.id == company.id
    assert status["status"] == "TRIAL"
    assert status["origin"] == "MANUAL"
    assert status["plan_code"] == "inicio"
    assert status["trial_reason"] == "Trial manual anterior"
    assert status["ends_at"] == trial_ends
    assert status["mercadopago_preapproval_id"] is None
    assert stored["checkout_previous_ai_subscription"] is None
    assert stored["mercadopago_cancelled_preapproval_id"] == "ai-pre-webhook-restore"
    assert _standard_snapshot(standard_subscription) == before_standard


def test_branch_vendor_monthly_json_checkout_includes_return_url(subscription_app):
    from company_billing import _checkout_redirect_response

    checkout_url = "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=branch-test"
    return_url = "/agentes-ia?agent=vendedor&branch_id=9#branch-vendors"

    with subscription_app.test_request_context(
        "/admin/subscription/branch-vendor/checkout",
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
        },
    ):
        response = _checkout_redirect_response(checkout_url, return_url=return_url)

    assert response.status_code == 200
    assert response.get_json() == {
        "success": True,
        "redirect_url": checkout_url,
        "return_url": return_url,
    }


def test_branch_vendor_monthly_checkout_reuses_reference_after_lost_response(
    subscription_app, monkeypatch
):
    from decimal import Decimal

    from app import Branch, Company, BranchVendorLicense, User, db

    company = Company(
        name="Empresa Branch Vendor Retry",
        active=True,
        contact_email="branch-admin@test.local",
        preferences_json=json.dumps(
            {"ai_agent": {"enabled": True, "plan_code": "vendedor", "status": "ACTIVA"}}
        ),
    )
    db.session.add(company)
    db.session.flush()
    user = User(
        username="branch_vendor_retry_admin",
        email="branch-admin@test.local",
        password_hash="x",
        role="admin",
        active=True,
        company_id=company.id,
    )
    branch = Branch(
        company_id=company.id,
        name="Sucursal Retry",
        code="RETRY",
        active=True,
        is_default=False,
    )
    db.session.add_all([user, branch])
    db.session.commit()

    monkeypatch.setattr(
        "services.ai_agent.branch_vendor_service.monthly_price_ars",
        lambda: Decimal("57600.00"),
    )
    calls = []
    search_calls = []
    remote_preapproval = {}

    def create_preapproval(self, **kwargs):
        calls.append(dict(kwargs))
        remote_preapproval.update({
            "id": "branch-vendor-preapproval-recovered",
            "status": "pending",
            "external_reference": kwargs["external_reference"],
            "init_point": "https://mp.test/subscriptions/checkout?preapproval_id=branch-vendor-preapproval-recovered",
            "auto_recurring": {"transaction_amount": kwargs["amount"], "currency_id": "ARS"},
        })
        # Mercado Pago accepted the contract but StockArMobile lost the reply.
        raise RuntimeError("simulated connection timeout after remote creation")

    def search_preapprovals(self, query):
        search_calls.append(query)
        if remote_preapproval and remote_preapproval["external_reference"] == query:
            return {"results": [{
                "id": remote_preapproval["id"],
                "external_reference": remote_preapproval["external_reference"],
            }]}
        return {"results": []}

    def get_preapproval(self, preapproval_id):
        assert preapproval_id == remote_preapproval["id"]
        return dict(remote_preapproval)

    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.create_preapproval",
        create_preapproval,
    )
    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.search_preapprovals",
        search_preapprovals,
    )
    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.get_preapproval",
        get_preapproval,
    )
    client = subscription_app.test_client()
    _login(client, user)
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
    }
    form = {"branch_id": str(branch.id), "payment_method": "automatic"}

    first = client.post(
        "/admin/subscription/branch-vendor/checkout",
        data=form,
        headers=headers,
    )
    assert first.status_code == 409
    assert first.get_json()["success"] is False

    license_row = BranchVendorLicense.query.filter_by(
        company_id=company.id,
        branch_id=branch.id,
    ).one()
    first_reference = license_row.external_reference
    assert first_reference
    assert license_row.preapproval_id is None

    retry = client.post(
        "/admin/subscription/branch-vendor/checkout",
        data=form,
        headers=headers,
    )
    assert retry.status_code == 200
    payload = retry.get_json()
    assert payload["success"] is True
    assert payload["redirect_url"].startswith("https://mp.test/")
    assert f"branch_id={branch.id}" in payload["return_url"]

    assert len(calls) == 1
    assert search_calls == [first_reference]
    assert calls[0]["external_reference"] == first_reference
    assert calls[0]["amount"] == 57600.0

    db.session.refresh(license_row)
    assert license_row.preapproval_id == "branch-vendor-preapproval-recovered"
    assert license_row.external_reference == first_reference
    assert license_row.status == "pending"


def test_branch_vendor_monthly_checkout_blocks_pending_qr(subscription_app, monkeypatch):
    from decimal import Decimal

    from app import Branch, BranchVendorLicense, Company, Payment, User, db

    company = Company(
        name="Empresa Branch QR Pending",
        active=True,
        contact_email="qr-admin@test.local",
        preferences_json=json.dumps(
            {"ai_agent": {"enabled": True, "plan_code": "vendedor", "status": "ACTIVA"}}
        ),
    )
    db.session.add(company)
    db.session.flush()
    user = User(
        username="branch_qr_pending_admin",
        email="qr-admin@test.local",
        password_hash="x",
        role="admin",
        active=True,
        company_id=company.id,
    )
    branch = Branch(
        company_id=company.id,
        name="Sucursal QR pendiente",
        code="QR-PEND",
        active=True,
        is_default=False,
    )
    db.session.add_all([user, branch])
    db.session.flush()
    license_row = BranchVendorLicense(
        company_id=company.id,
        branch_id=branch.id,
        status="not_contracted",
        amount=Decimal("57600.00"),
        currency="ARS",
        auto_renew=False,
        cancel_at_period_end=False,
    )
    db.session.add(license_row)
    db.session.flush()
    db.session.add(
        Payment(
            company_id=company.id,
            subscription_id=None,
            user_id=user.id,
            amount=Decimal("57600.00"),
            currency="ARS",
            status="pending",
            payment_method="mercadopago_branch_vendor_qr",
            provider="mercadopago_branch_vendor_qr",
            external_reference=(
                f"branch_vendor_agent:true|flow:branch_vendor_qr|company_id:{company.id}|"
                f"branch_id:{branch.id}|license_id:{license_row.id}|payment_record_id:71|user_id:{user.id}"
            ),
        )
    )
    db.session.commit()

    monkeypatch.setattr(
        "services.ai_agent.branch_vendor_service.monthly_price_ars",
        lambda: Decimal("57600.00"),
    )
    create_calls = []
    monkeypatch.setattr(
        "services.mercadopago_service.MercadoPagoService.create_preapproval",
        lambda self, **kwargs: create_calls.append(kwargs),
    )

    client = subscription_app.test_client()
    _login(client, user)
    response = client.post(
        "/admin/subscription/branch-vendor/checkout",
        data={"branch_id": str(branch.id), "payment_method": "automatic"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
    )

    assert response.status_code == 409
    assert "QR pendiente" in response.get_json()["error"]
    assert create_calls == []


def test_branch_vendor_qr_blocks_uncertain_monthly_preapproval(subscription_app, monkeypatch):
    from decimal import Decimal

    from app import Branch, BranchVendorLicense, Company, User, db

    company = Company(
        name="Empresa Branch Monthly Pending",
        active=True,
        contact_email="monthly-admin@test.local",
        preferences_json=json.dumps(
            {"ai_agent": {"enabled": True, "plan_code": "vendedor", "status": "ACTIVA"}}
        ),
    )
    db.session.add(company)
    db.session.flush()
    user = User(
        username="branch_monthly_pending_admin",
        email="monthly-admin@test.local",
        password_hash="x",
        role="admin",
        active=True,
        company_id=company.id,
    )
    branch = Branch(
        company_id=company.id,
        name="Sucursal mensual incierto",
        code="MONTH-PEND",
        active=True,
        is_default=False,
    )
    db.session.add_all([user, branch])
    db.session.flush()
    license_row = BranchVendorLicense(
        company_id=company.id,
        branch_id=branch.id,
        status="pending",
        payment_mode="automatic",
        amount=Decimal("57600.00"),
        currency="ARS",
        preapproval_id=None,
        auto_renew=True,
        cancel_at_period_end=False,
    )
    db.session.add(license_row)
    db.session.flush()
    license_row.external_reference = (
        f"branch_vendor_agent:true|flow:branch_vendor_agent|company_id:{company.id}|"
        f"branch_id:{branch.id}|license_id:{license_row.id}|user_id:{user.id}|nonce:uncertain-monthly"
    )
    db.session.commit()

    monkeypatch.setattr(
        "services.ai_agent.branch_vendor_service.monthly_price_ars",
        lambda: Decimal("57600.00"),
    )
    client = subscription_app.test_client()
    _login(client, user)
    response = client.post(
        "/admin/subscription/branch-vendor/checkout",
        data={"branch_id": str(branch.id), "payment_method": "qr"},
        headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
    )

    assert response.status_code == 409
    assert "pendiente de conciliación" in response.get_json()["error"]
