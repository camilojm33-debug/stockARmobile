from pathlib import Path

import pytest
from flask import session
from flask_wtf.csrf import generate_csrf

from app import (
    AuditLog, Branch, Company, Quote, QuoteDelivery, QuoteItem,
    QuoteItemPickupEvent, User, UserBranchAccess, db,
)
from services.quote_pickup_service import _decimal


ROOT = Path(__file__).resolve().parents[1]
AI_MARKER = "Pedido generado por el Vendedor 24 hs de StockARmobile."


@pytest.fixture
def pickup_scenario(company_membership_app):
    app = company_membership_app
    with app.app_context():
        company = Company(name="Pickup A", active=True)
        other_company = Company(name="Pickup B", active=True)
        db.session.add_all([company, other_company])
        db.session.flush()
        branch = Branch(company_id=company.id, name="Central", code="A", active=True, is_default=True)
        other_branch = Branch(company_id=company.id, name="Otra", code="B", active=True)
        foreign_branch = Branch(company_id=other_company.id, name="Central", code="C", active=True, is_default=True)
        db.session.add_all([branch, other_branch, foreign_branch])
        db.session.flush()
        admin = User(username="pickup-admin", email="pickup-admin@example.test", password_hash="test",
                     role="admin", active=True, company_id=company.id)
        authorized = User(username="pickup-allowed", email="pickup-allowed@example.test", password_hash="test",
                          role="user", active=True, company_id=company.id, permissions_json='["ai_access"]')
        denied = User(username="pickup-denied", email="pickup-denied@example.test", password_hash="test",
                      role="user", active=True, company_id=company.id, permissions_json="[]")
        db.session.add_all([admin, authorized, denied])
        db.session.flush()
        for employee in (authorized, denied):
            db.session.add(UserBranchAccess(company_id=company.id, user_id=employee.id, branch_id=branch.id))
        quotes = {}
        for key, owner, location in (
            ("own", company, branch),
            ("other_branch", company, other_branch),
            ("other_company", other_company, foreign_branch),
        ):
            quote = Quote(number=f"PICKUP-{key}", company_id=owner.id, branch_id=location.id,
                          created_by_user_id=admin.id, observations=AI_MARKER, status="CONVERTIDO")
            db.session.add(quote)
            db.session.flush()
            item = QuoteItem(quote_id=quote.id, description="Producto", quantity=2, unit_price=10)
            delivery = QuoteDelivery(quote_id=quote.id, company_id=owner.id, method="retiro")
            db.session.add_all([item, delivery])
            db.session.flush()
            quotes[key] = (quote.id, item.id)
        db.session.commit()
        data = {
            "app": app, "company": company.id, "branch": branch.id,
            "admin": admin.id, "authorized": authorized.id, "denied": denied.id,
            "quotes": quotes,
        }
    return data


def _pickup_client(scenario, role):
    client = scenario["app"].test_client()
    with client.session_transaction() as browser:
        browser["_user_id"] = str(scenario[role])
        browser["_fresh"] = True
        browser["stockarmobile_active_branch_id"] = scenario["branch"]
    return client


def _pickup_post(client, quote, *, csrf_token=None):
    quote_id, item_id = quote
    data = {"quote_item_id": item_id, "quantity": "1"}
    if csrf_token:
        data["csrf_token"] = csrf_token
    return client.post(f"/pedidos-ia/{quote_id}/retirar-item", data=data)


def _assert_pickup_state(app, quote_id, *, count, status, audit_count):
    with app.app_context():
        assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == count
        assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == status
        assert AuditLog.query.filter_by(action="ai_quote_item_pickup", entity_id=quote_id).count() == audit_count


@pytest.mark.parametrize("role,expected", [("denied", 403), ("authorized", 302), ("admin", 302)])
def test_ai_item_pickup_requires_permission_and_records_audit(pickup_scenario, role, expected):
    scenario = pickup_scenario
    response = _pickup_post(_pickup_client(scenario, role), scenario["quotes"]["own"])
    assert response.status_code == expected
    saved = int(expected == 302)
    _assert_pickup_state(scenario["app"], scenario["quotes"]["own"][0],
                         count=saved, status="partial" if saved else "pending", audit_count=saved)
    if saved:
        with scenario["app"].app_context():
            event = QuoteItemPickupEvent.query.filter_by(quote_id=scenario["quotes"]["own"][0]).one()
            audit = AuditLog.query.filter_by(action="ai_quote_item_pickup", entity_id=event.quote_id).one()
            assert event.company_id == audit.company_id == scenario["company"]
            assert event.picked_up_by_user_id == audit.user_id == scenario[role]
            assert event.quantity == 1


@pytest.mark.parametrize("target", ["other_branch", "other_company"])
def test_ai_item_pickup_rejects_other_branch_and_company(pickup_scenario, target):
    scenario = pickup_scenario
    response = _pickup_post(_pickup_client(scenario, "authorized"), scenario["quotes"][target])
    assert response.status_code == 404
    _assert_pickup_state(scenario["app"], scenario["quotes"][target][0],
                         count=0, status="pending", audit_count=0)


def test_ai_item_pickup_uses_selected_branch_when_employee_has_multiple(pickup_scenario, monkeypatch):
    scenario = pickup_scenario
    monkeypatch.setattr("stockarmobile.branch_context.multibranch_enabled", lambda company: True)
    with scenario["app"].app_context():
        other_branch_id = db.session.get(Quote, scenario["quotes"]["other_branch"][0]).branch_id
        db.session.add(UserBranchAccess(company_id=scenario["company"],
                                        user_id=scenario["authorized"], branch_id=other_branch_id))
        db.session.commit()
    client = _pickup_client(scenario, "authorized")
    assert _pickup_post(client, scenario["quotes"]["other_branch"]).status_code == 404
    with client.session_transaction() as browser:
        browser["stockarmobile_active_branch_id"] = other_branch_id
    assert _pickup_post(client, scenario["quotes"]["other_branch"]).status_code == 302
    _assert_pickup_state(scenario["app"], scenario["quotes"]["other_branch"][0],
                         count=1, status="partial", audit_count=1)


def test_ai_item_pickup_rejects_item_from_another_quote(pickup_scenario):
    scenario = pickup_scenario
    quote_id = scenario["quotes"]["own"][0]
    foreign_item_id = scenario["quotes"]["other_company"][1]
    response = _pickup_post(_pickup_client(scenario, "authorized"), (quote_id, foreign_item_id))
    assert response.status_code == 404
    _assert_pickup_state(scenario["app"], quote_id, count=0, status="pending", audit_count=0)


def test_ai_item_pickup_requires_valid_csrf(pickup_scenario, monkeypatch):
    scenario = pickup_scenario
    monkeypatch.setitem(scenario["app"].config, "WTF_CSRF_ENABLED", True)
    client = _pickup_client(scenario, "authorized")
    assert _pickup_post(client, scenario["quotes"]["own"]).status_code == 400
    assert _pickup_post(client, scenario["quotes"]["own"], csrf_token="invalid").status_code == 400
    _assert_pickup_state(scenario["app"], scenario["quotes"]["own"][0],
                         count=0, status="pending", audit_count=0)
    with scenario["app"].test_request_context():
        token = generate_csrf()
        csrf_secret = session["csrf_token"]
    with client.session_transaction() as browser:
        browser["csrf_token"] = csrf_secret
    assert _pickup_post(client, scenario["quotes"]["own"], csrf_token=token).status_code == 302
    _assert_pickup_state(scenario["app"], scenario["quotes"]["own"][0],
                         count=1, status="partial", audit_count=1)


@pytest.mark.parametrize("failure_point", ["audit", "audit_insert", "response"])
def test_ai_item_pickup_rolls_back_when_auditing_or_response_fails(pickup_scenario, monkeypatch, failure_point):
    import stockarmobile.audit as audit
    from sqlalchemy import event

    scenario = pickup_scenario
    monkeypatch.setitem(scenario["app"].config, "PROPAGATE_EXCEPTIONS", False)
    original = audit.record_audit_entry
    calls = []

    def failing_audit(*args, **kwargs):
        calls.append(kwargs["action"])
        original(*args, **kwargs)
        if failure_point == "audit":
            raise RuntimeError("simulated audit failure")

    monkeypatch.setattr(audit, "record_audit_entry", failing_audit)
    def failing_insert(mapper, connection, target):
        if target.action == "ai_quote_item_pickup":
            raise RuntimeError("simulated audit insert failure")

    if failure_point == "audit_insert":
        event.listen(AuditLog, "before_insert", failing_insert)
    if failure_point == "response":
        def failing_url_for(*args, **kwargs):
            raise RuntimeError("simulated response failure")

        monkeypatch.setattr("whatsapp_agent.url_for", failing_url_for)
    client = _pickup_client(scenario, "authorized")
    try:
        response = _pickup_post(client, scenario["quotes"]["own"])
    finally:
        if failure_point == "audit_insert":
            event.remove(AuditLog, "before_insert", failing_insert)
    assert response.status_code == 500
    assert calls == ["ai_quote_item_pickup"]
    with client.session_transaction() as browser:
        assert not browser.get("_flashes")
    _assert_pickup_state(scenario["app"], scenario["quotes"]["own"][0],
                         count=0, status="pending", audit_count=0)


def test_standard_quote_pickup_still_commits(pickup_scenario):
    scenario = pickup_scenario
    quote_id, item_id = scenario["quotes"]["own"]
    response = _pickup_client(scenario, "admin").post(
        f"/presupuestos/{quote_id}/retirar-item", data={"quote_item_id": item_id, "quantity": "1"}
    )
    assert response.status_code == 302
    with scenario["app"].app_context():
        assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == 1
        assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == "partial"
        assert AuditLog.query.filter_by(action="quote_item_pickup", entity_id=quote_id).count() == 1


@pytest.mark.parametrize("role,expected", [("denied", 403), ("authorized", 302), ("admin", 302)])
def test_ai_full_pickup_requires_permission_and_records_audit(pickup_scenario, role, expected):
    scenario = pickup_scenario
    quote_id, item_id = scenario["quotes"]["own"]
    response = _pickup_client(scenario, role).post(f"/pedidos-ia/{quote_id}/retirar")
    assert response.status_code == expected
    with scenario["app"].app_context():
        events = QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).all()
        audits = AuditLog.query.filter_by(action="ai_quote_pickup_all", entity_id=quote_id).all()
        if expected == 403:
            assert events == []
            assert audits == []
            assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == "pending"
        else:
            assert len(events) == len(audits) == 1
            assert events[0].quote_item_id == item_id
            assert events[0].quantity == 2
            assert events[0].picked_up_by_user_id == audits[0].user_id == scenario[role]
            assert events[0].company_id == audits[0].company_id == scenario["company"]
            assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == "picked_up"


@pytest.mark.parametrize("target", ["other_branch", "other_company"])
def test_ai_full_pickup_rejects_other_branch_and_company(pickup_scenario, target):
    scenario = pickup_scenario
    quote_id = scenario["quotes"][target][0]
    response = _pickup_client(scenario, "authorized").post(f"/pedidos-ia/{quote_id}/retirar")
    assert response.status_code == 404
    with scenario["app"].app_context():
        assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == 0
        assert AuditLog.query.filter_by(action="ai_quote_pickup_all", entity_id=quote_id).count() == 0
        assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == "pending"


def test_ai_full_pickup_records_only_remaining_quantities_once(pickup_scenario):
    from decimal import Decimal

    scenario = pickup_scenario
    quote_id, first_item_id = scenario["quotes"]["own"]
    with scenario["app"].app_context():
        second = QuoteItem(quote_id=quote_id, description="Segundo", quantity=3.125, unit_price=10)
        db.session.add(second)
        db.session.add(QuoteItemPickupEvent(
            company_id=scenario["company"], quote_id=quote_id, quote_item_id=first_item_id,
            quantity=Decimal("0.750"), picked_up_by_user_id=scenario["authorized"],
        ))
        db.session.commit()
        second_item_id = second.id
    client = _pickup_client(scenario, "authorized")
    assert client.post(f"/pedidos-ia/{quote_id}/retirar").status_code == 302
    assert client.post(f"/pedidos-ia/{quote_id}/retirar").status_code == 302
    with scenario["app"].app_context():
        events = QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).order_by(QuoteItemPickupEvent.id).all()
        assert [(row.quote_item_id, row.quantity) for row in events] == [
            (first_item_id, Decimal("0.750")), (first_item_id, Decimal("1.250")),
            (second_item_id, Decimal("3.125")),
        ]
        assert AuditLog.query.filter_by(action="ai_quote_pickup_all", entity_id=quote_id).count() == 1
        assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == "picked_up"


def test_full_pickup_service_keeps_default_commit(pickup_scenario):
    from services.quote_pickup_service import register_all_remaining_pickup

    scenario = pickup_scenario
    quote_id, _ = scenario["quotes"]["own"]
    with scenario["app"].app_context():
        changed, status = register_all_remaining_pickup(
            company_id=scenario["company"], quote_id=quote_id, actor_user_id=scenario["admin"],
        )
        db.session.remove()
        assert (changed, status) == (1, "picked_up")
        assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == 1
        assert QuoteDelivery.query.filter_by(quote_id=quote_id).one().pickup_status == "picked_up"


def test_ai_full_pickup_requires_valid_csrf(pickup_scenario, monkeypatch):
    scenario = pickup_scenario
    quote_id, _ = scenario["quotes"]["own"]
    monkeypatch.setitem(scenario["app"].config, "WTF_CSRF_ENABLED", True)
    client = _pickup_client(scenario, "authorized")
    assert client.post(f"/pedidos-ia/{quote_id}/retirar").status_code == 400
    with scenario["app"].app_context():
        assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == 0
    with scenario["app"].test_request_context():
        token = generate_csrf()
        csrf_secret = session["csrf_token"]
    with client.session_transaction() as browser:
        browser["csrf_token"] = csrf_secret
    assert client.post(f"/pedidos-ia/{quote_id}/retirar", data={"csrf_token": token}).status_code == 302
    with scenario["app"].app_context():
        assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == 1
        assert AuditLog.query.filter_by(action="ai_quote_pickup_all", entity_id=quote_id).count() == 1


@pytest.mark.parametrize("failure_point", ["audit_after_flush", "audit_insert", "response", "commit_after_flush"])
def test_ai_full_pickup_rolls_back_events_status_and_audit(pickup_scenario, monkeypatch, caplog, failure_point):
    import stockarmobile.audit as audit
    from sqlalchemy import event, func, select
    from sqlalchemy.orm import Session

    scenario = pickup_scenario
    quote_id, _ = scenario["quotes"]["own"]
    with scenario["app"].app_context():
        db.session.add(QuoteItem(quote_id=quote_id, description="Segundo", quantity=3, unit_price=10))
        db.session.commit()
    monkeypatch.setitem(scenario["app"].config, "PROPAGATE_EXCEPTIONS", False)
    original = audit.record_audit_entry
    calls = []
    commit_state = {}
    rollback_calls = []

    def failing_audit(*args, **kwargs):
        calls.append(kwargs["action"])
        original(*args, **kwargs)
        if failure_point == "audit_after_flush":
            db.session.flush()
            assert QuoteItemPickupEvent.query.filter_by(quote_id=quote_id).count() == 2
            assert AuditLog.query.filter_by(action="ai_quote_pickup_all", entity_id=quote_id).count() == 1
            raise RuntimeError("simulated failure after audit insert")

    def failing_insert(mapper, connection, target):
        if target.action == "ai_quote_pickup_all":
            raise RuntimeError("simulated audit insert failure")

    def failing_commit(db_session):
        commit_state["flashes"] = list(session.get("_flashes", []))
        db_session.flush()
        commit_state["events"] = db_session.query(QuoteItemPickupEvent).filter_by(quote_id=quote_id).count()
        commit_state["audits"] = db_session.query(AuditLog).filter_by(
            action="ai_quote_pickup_all", entity_id=quote_id,
        ).count()
        commit_state["delivery"] = db_session.query(QuoteDelivery).filter_by(quote_id=quote_id).one().pickup_status
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(audit, "record_audit_entry", failing_audit)
    if failure_point == "audit_insert":
        event.listen(AuditLog, "before_insert", failing_insert)
    if failure_point == "response":
        def failing_url_for(*args, **kwargs):
            raise RuntimeError("simulated response failure")

        monkeypatch.setattr("whatsapp_agent.url_for", failing_url_for)
    client = _pickup_client(scenario, "authorized")
    if failure_point == "commit_after_flush":
        original_rollback = db.session.rollback

        def observed_rollback():
            rollback_calls.append(commit_state.get("events") == 2 and commit_state.get("audits") == 1)
            return original_rollback()

        monkeypatch.setattr(db.session, "rollback", observed_rollback)
        with client.session_transaction() as browser:
            browser["_flashes"] = [("info", "Mensaje anterior")]
        event.listen(Session, "before_commit", failing_commit)
    try:
        response = client.post(f"/pedidos-ia/{quote_id}/retirar")
    finally:
        if failure_point == "audit_insert":
            event.remove(AuditLog, "before_insert", failing_insert)
        if failure_point == "commit_after_flush":
            event.remove(Session, "before_commit", failing_commit)
    assert response.status_code == 500
    assert calls == ["ai_quote_pickup_all"]
    with client.session_transaction() as browser:
        assert not browser.get("_flashes")
    if failure_point == "commit_after_flush":
        assert commit_state == {
            "flashes": [
                ("info", "Mensaje anterior"),
                ("success", "Se registraron todas las cantidades pendientes del retiro."),
            ],
            "events": 2,
            "audits": 1,
            "delivery": "picked_up",
        }
        assert rollback_calls == [True], "El endpoint debe ejecutar rollback tras el fallo del commit."
        assert b"Se registraron todas las cantidades pendientes del retiro." not in response.data
        assert "simulated commit failure" in caplog.text
        assert "NameError" not in caplog.text
    with scenario["app"].app_context():
        with db.engine.connect() as connection:
            assert connection.scalar(
                select(func.count()).select_from(QuoteItemPickupEvent).filter_by(quote_id=quote_id)
            ) == 0
            assert connection.scalar(
                select(func.count()).select_from(AuditLog).filter_by(
                    action="ai_quote_pickup_all", entity_id=quote_id,
                )
            ) == 0
            assert connection.scalar(
                select(QuoteDelivery.pickup_status).filter_by(quote_id=quote_id)
            ) == "pending"


def test_pickup_quantity_parser_accepts_decimal_units_and_rejects_invalid_values():
    assert _decimal("2.500") == 2.5
    assert _decimal(3) == 3
    for value in ("-1", "NaN", "Infinity", "abc"):
        try:
            _decimal(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid pickup quantity accepted: {value}")


def test_standard_and_ai_quotes_share_item_level_pickup_service_and_endpoints():
    service = (ROOT / "services/quote_pickup_service.py").read_text(encoding="utf-8")
    standard = (ROOT / "quotes.py").read_text(encoding="utf-8")
    ai = (ROOT / "whatsapp_agent.py").read_text(encoding="utf-8")
    standard_template = (ROOT / "templates/presupuestos/view.html").read_text(encoding="utf-8")
    ai_template = (ROOT / "templates/ai_agent/order_detail.html").read_text(encoding="utf-8")

    assert "register_item_pickup" in service
    assert "register_all_remaining_pickup" in service
    assert '"/<int:quote_id>/retirar-item"' in standard
    assert '"/pedidos-ia/<int:quote_id>/retirar-item"' in ai
    assert "quote_item_id" in standard_template
    assert "quote_item_id" in ai_template
    assert "remaining_quantity" in standard_template
    assert "remaining_quantity" in ai_template
    assert "pickup_summary.picked_quantity" in ai_template


def test_pickup_event_migration_is_tenant_scoped_and_auditable():
    migration = (ROOT / "migrations/versions/20261123_01_quote_item_pickup.py").read_text(encoding="utf-8")
    model = (ROOT / "app.py").read_text(encoding="utf-8")
    service = (ROOT / "services/quote_pickup_service.py").read_text(encoding="utf-8")

    assert "quote_item_pickup_events" in migration
    assert 'ForeignKey("companies.id"' in model
    assert 'ForeignKey("quote_items.id"' in model
    assert "picked_up_by_user_id" in model
    assert "company_id=int(company_id)" in service
    assert "remaining = max(quoted - _decimal(picked_before), Decimal(\"0\"))" in service
    # Pickup records must not become a sale/payment/stock mutation pathway.
    assert "Sale(" not in service
    assert "Payment(" not in service
