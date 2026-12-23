from concurrent.futures import ThreadPoolExecutor
import base64
from datetime import timedelta
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event, Lock
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import Branch, CashSession, Company, Payment, PosQrCreationRequest, Product, User, critical_journal_store, db, utcnow
from services.mercadopago_oauth_service import MercadoPagoOAuthService
from services.mercadopago_service import MercadoPagoService
from stockarmobile.branch_inventory import set_branch_stock


@pytest.fixture
def qr_case(app, monkeypatch):
    company = Company(name="QR test", active=True, trial_ends_at=utcnow() + timedelta(days=10))
    db.session.add(company)
    db.session.flush()
    branch = Branch(company_id=company.id, name="Central", code="QR", active=True, is_default=True)
    user = User(username="qr-user", email="qr@example.test", password_hash="test", role="admin",
                active=True, company_id=company.id)
    product = Product(company_id=company.id, barcode="qr-item", name="QR item", stock=10,
                      price=20, cost_price=10, active=True)
    db.session.add_all([branch, user, product])
    db.session.flush()
    set_branch_stock(product, branch.id, 10)
    db.session.add(CashSession(company_id=company.id, branch_id=branch.id, user_id=user.id, status="abierta"))
    db.session.commit()
    critical_journal_store.ensure_schema()
    critical_journal_store.clear_company(company.id)
    monkeypatch.setattr(MercadoPagoOAuthService, "get_connection",
                        lambda self, *, company_id: SimpleNamespace(mp_user_id="collector"))
    monkeypatch.setattr(MercadoPagoOAuthService, "ensure_access_token",
                        lambda self, *, company_id: "test-token")
    monkeypatch.setattr(MercadoPagoService, "debug_fetch_pos_catalog",
                        lambda self, **kwargs: {"status_code": 200, "response": {"results": []}})
    return {"company": company.id, "user": user.id, "branch": branch.id, "product": product.id}


def _client(app, case):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(case["user"])
        session["_fresh"] = True
    return client


def _post(client, case, **overrides):
    return client.post(
        "/ventas/api/mp-qr/create",
        headers={"X-Cart-Tenant": f'{case["company"]}:{case["user"]}', "X-Pos-Request-Id": "qr-test-key"},
        json={"items": [{"productId": case["product"], "quantity": 1}], "checkout_token": "checkout-test",
              **overrides},
    )


def test_response_lost_never_recreates_preference(app, qr_case, monkeypatch):
    calls = []

    def lost(self, **kwargs):
        calls.append(kwargs)
        raise TimeoutError("response lost")

    monkeypatch.setattr(MercadoPagoService, "create_pos_checkout_preference", lost)
    client = _client(app, qr_case)
    for _ in range(5):
        response = _post(client, qr_case)
        assert response.status_code == 409
        assert response.json["code"] == "pos_qr_verification_required"
    assert len(calls) == 1
    assert PosQrCreationRequest.query.one().state == "uncertain"
    assert Payment.query.count() == 1
    journal = critical_journal_store.rows_for_company(qr_case["company"])[0]
    assert journal["external_call_count"] == 1
    assert journal["external_created"] is False
    assert _post(client, qr_case, note="changed").status_code == 409


def test_recovery_requires_one_matching_preference(app, qr_case, monkeypatch):
    sent = {}

    def lost(self, **kwargs):
        sent.update(kwargs)
        raise TimeoutError("response lost")

    monkeypatch.setattr(MercadoPagoService, "create_pos_checkout_preference", lost)
    client = _client(app, qr_case)
    assert _post(client, qr_case).status_code == 409
    verify = lambda: client.post(
        "/ventas/api/mp-qr/verify",
        headers={"X-Cart-Tenant": f'{qr_case["company"]}:{qr_case["user"]}'},
        json={"request_key": "qr-test-key"},
    )
    for total in (0, 2):
        monkeypatch.setattr(MercadoPagoService, "search_pos_checkout_preferences",
                            lambda self, total=total, **kwargs: {"total": total, "elements": []})
        assert verify().status_code == 409

    preference = {
        "id": "pref-test", "collector_id": "collector", "external_reference": sent["external_reference"],
        "init_point": "https://mercadopago.test/preference",
        "items": [{"id": sent["external_reference"], "title": sent["title"],
                   "description": "Cobro QR Mercado Pago desde POS", "currency_id": sent["currency"],
                   "unit_price": sent["amount"], "quantity": 1}],
        "metadata": {"flow": "pos_sale", "company_id": sent["company_id"], "user_id": sent["user_id"],
                     **sent["metadata"]},
    }
    monkeypatch.setattr(MercadoPagoService, "search_pos_checkout_preferences",
                        lambda self, **kwargs: {"total": 1, "elements": [
                            {"id": "pref-test", "external_reference": sent["external_reference"]}]})
    monkeypatch.setattr(MercadoPagoService, "get_pos_checkout_preference",
                        lambda self, **kwargs: preference)
    monkeypatch.setattr(MercadoPagoOAuthService, "get_connection",
                        lambda self, *, company_id: SimpleNamespace(mp_user_id="other-collector"))
    assert verify().status_code == 409
    monkeypatch.setattr(MercadoPagoOAuthService, "get_connection",
                        lambda self, *, company_id: SimpleNamespace(mp_user_id="collector"))
    preference["items"][0]["unit_price"] += 1
    assert verify().status_code == 409
    preference["items"][0]["unit_price"] -= 1
    recovered = verify()
    assert recovered.status_code == 200
    assert recovered.json["status"] == "recovered"
    assert _post(client, qr_case).json["preference_id"] == "pref-test"
    Payment.query.one().preference_id = "different"
    db.session.commit()
    assert verify().status_code == 409
    assert _post(client, qr_case).status_code == 409


def test_record_mismatch_and_other_tenant_never_return_qr(app, qr_case, monkeypatch):
    monkeypatch.setattr(
        MercadoPagoService, "create_pos_checkout_preference",
        lambda self, **kwargs: {"id": "pref-test", "init_point": "https://mercadopago.test/preference"},
    )
    client = _client(app, qr_case)
    assert _post(client, qr_case).status_code == 200
    payment = Payment.query.one()
    payment.amount += 1
    db.session.commit()
    assert _post(client, qr_case).status_code == 409
    db.session.delete(payment)
    db.session.commit()
    assert _post(client, qr_case).status_code == 409

    company = Company(name="Otro QR", active=True, trial_ends_at=utcnow() + timedelta(days=10))
    db.session.add(company)
    db.session.flush()
    branch = Branch(company_id=company.id, name="Central", code="QR-OTHER", active=True, is_default=True)
    user = User(username="qr-other", email="qr-other@example.test", password_hash="test", role="admin",
                active=True, company_id=company.id)
    db.session.add_all([branch, user])
    db.session.flush()
    db.session.add(CashSession(company_id=company.id, branch_id=branch.id, user_id=user.id, status="abierta"))
    db.session.commit()
    foreign_case = {**qr_case, "company": company.id, "user": user.id, "branch": branch.id}
    response = _post(_client(app, foreign_case), foreign_case)
    assert response.status_code == 409
    assert "checkout_url" not in response.json


def test_uncertain_result_is_not_recreated_after_session_restart(app, qr_case, monkeypatch):
    calls = []

    def lost(self, **kwargs):
        calls.append(kwargs)
        raise TimeoutError("response lost")

    monkeypatch.setattr(MercadoPagoService, "create_pos_checkout_preference", lost)
    client = _client(app, qr_case)
    assert _post(client, qr_case).status_code == 409
    db.session.remove()
    operation = PosQrCreationRequest.query.one()
    assert operation.state == "uncertain"
    journal = critical_journal_store.rows_for_company(qr_case["company"])[0]
    assert journal["state"] == "uncertain"
    assert journal["external_call_count"] == 1
    replay = _post(_client(app, qr_case), qr_case)
    assert replay.status_code == 409
    assert replay.json["code"] == "pos_qr_verification_required"
    assert len(calls) == 1


def test_missing_independent_journal_blocks_critical_operations(monkeypatch):
    from services.critical_operation_journal_store import (
        CriticalJournalUnavailable,
        CriticalOperationJournalStore,
    )

    monkeypatch.delenv("CRITICAL_JOURNAL_DATABASE_URL", raising=False)
    store = CriticalOperationJournalStore(app_database_url=None)
    with pytest.raises(CriticalJournalUnavailable, match="no disponible"):
        store.require_available()


def test_external_journal_migration_command_verifies_schema(monkeypatch):
    url = os.getenv("CRITICAL_JOURNAL_DATABASE_URL")
    if not url:
        pytest.skip("requires CRITICAL_JOURNAL_DATABASE_URL")
    monkeypatch.setenv("CRITICAL_JOURNAL_DATABASE_URL", url)
    from scripts.migrate_critical_operation_journal import main
    assert main() == 0




def test_qr_migration_in_isolated_postgresql_schema(app, monkeypatch):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("requires disposable PostgreSQL")
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).resolve().parents[1] / "migrations/versions/20261220_03_pos_qr_creation_request.py"
    spec = importlib.util.spec_from_file_location("qr_creation_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with db.engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text("CREATE TEMP TABLE qr_migration_anchor (id INTEGER)"))
            connection.execute(text("SET LOCAL search_path TO pg_temp"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            insert = text(
                "INSERT INTO pos_qr_creation_requests "
                "(request_key, company_id, user_id, branch_id, payload_hash, payment_id, "
                "external_reference, collector_id, state, expected_json) "
                "VALUES ('key', 1, 1, 1, 'hash', 1, 'ref', 'collector', 'processing', '{}')"
            )
            connection.execute(insert)
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(insert)
            with pytest.raises(RuntimeError, match="no vacío"):
                migration.downgrade()
            connection.execute(text("DELETE FROM pos_qr_creation_requests"))
            migration.downgrade()
        finally:
            transaction.rollback()


@pytest.mark.parametrize("legacy_worker", [False, True])
def test_qr_lost_response_two_tabs_and_worker_restart(app, qr_case, monkeypatch, legacy_worker):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("requires disposable PostgreSQL")
    node = shutil.which("node")
    if not node or subprocess.run([node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("requires Node.js and Playwright")
    from werkzeug.serving import make_server

    calls = []

    def lost(self, **kwargs):
        calls.append(kwargs)
        raise TimeoutError("provider response lost")

    monkeypatch.setattr(MercadoPagoService, "create_pos_checkout_preference", lost)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cookie = _client(app, qr_case).get_cookie("session")
        legacy = ""
        if legacy_worker:
            worker = subprocess.check_output(
                ["git", "show", "HEAD:static/service-worker.js"],
                cwd=Path(__file__).resolve().parents[1],
            )
            assert b"stockarmobile-pwa-v20" in worker
            legacy = base64.b64encode(worker).decode("ascii")
        result = subprocess.run(
            [node, str(Path(__file__).with_name("pos_qr_idempotency_browser.cjs"))],
            env={**os.environ, "STOCK_TEST_URL": f"http://127.0.0.1:{server.server_port}",
                 "STOCK_TEST_COOKIE": cookie.value, "STOCK_PRODUCT_ID": str(qr_case["product"]),
                 "STOCK_TEST_LEGACY_WORKER": legacy},
            capture_output=True, text=True, timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(calls) == 1
        db.session.expire_all()
        assert PosQrCreationRequest.query.one().state == "uncertain"
        assert Payment.query.count() == 1
        journal = critical_journal_store.rows_for_company(qr_case["company"])[0]
        assert journal["external_call_count"] == 1
        assert journal["external_created"] is False
    finally:
        server.shutdown()
        thread.join(timeout=10)


def test_concurrent_lost_response_has_one_external_call_postgresql(app, qr_case, monkeypatch):
    if db.engine.dialect.name != "postgresql":
        pytest.skip("requires disposable PostgreSQL")
    started, release = Event(), Event()
    calls, lock = [], Lock()

    def lost(self, **kwargs):
        with lock:
            calls.append(kwargs)
        started.set()
        assert release.wait(20)
        raise TimeoutError("response lost")

    monkeypatch.setattr(MercadoPagoService, "create_pos_checkout_preference", lost)

    def send():
        return _post(_client(app, qr_case), qr_case).status_code

    with ThreadPoolExecutor(max_workers=5) as executor:
        first = executor.submit(send)
        assert started.wait(20)
        others = [executor.submit(send) for _ in range(4)]
        assert [future.result(timeout=20) for future in others] == [409] * 4
        release.set()
        assert first.result(timeout=20) == 409
    db.session.expire_all()
    assert len(calls) == 1
    assert PosQrCreationRequest.query.count() == 1
    assert Payment.query.count() == 1


def test_production_journal_rejects_application_database_fallback(app, monkeypatch):
    from services.critical_operation_journal_store import (
        CriticalJournalUnavailable,
        CriticalOperationJournalStore,
    )

    monkeypatch.delenv("CRITICAL_JOURNAL_DATABASE_URL", raising=False)
    store = CriticalOperationJournalStore(
        app_database_url="sqlite:///:memory:",
        fallback_db=db,
    )
    with pytest.raises(CriticalJournalUnavailable, match="independiente"):
        store.require_available(require_independent=True)


def test_production_journal_rejects_same_postgresql_service(monkeypatch):
    from services.critical_operation_journal_store import (
        CriticalJournalUnavailable,
        CriticalOperationJournalStore,
    )

    monkeypatch.setenv(
        "CRITICAL_JOURNAL_DATABASE_URL",
        "postgresql+psycopg://journal:test@postgres.internal:5432/journal",
    )
    store = CriticalOperationJournalStore(
        app_database_url="postgresql+psycopg://app:test@postgres.internal:5432/commercial",
    )
    try:
        assert not store.is_independent
        with pytest.raises(CriticalJournalUnavailable, match="independiente"):
            store.require_available(require_independent=True)
    finally:
        if store._engine is not None:
            store._engine.dispose()


def test_production_journal_accepts_distinct_postgresql_service(monkeypatch):
    from services.critical_operation_journal_store import CriticalOperationJournalStore

    monkeypatch.setenv(
        "CRITICAL_JOURNAL_DATABASE_URL",
        "postgresql+psycopg://journal:test@journal.internal:5432/journal",
    )
    store = CriticalOperationJournalStore(
        app_database_url="postgresql+psycopg://app:test@commercial.internal:5432/commercial",
    )
    try:
        assert store.is_independent
    finally:
        if store._engine is not None:
            store._engine.dispose()


def test_missing_local_qr_record_but_live_journal_blocks_new_preference(app, qr_case, monkeypatch):
    calls = []

    def created(self, **kwargs):
        calls.append(kwargs)
        return {
            "id": "pref-durable",
            "init_point": "https://mercadopago.test/pref-durable",
        }

    monkeypatch.setattr(MercadoPagoService, "create_pos_checkout_preference", created)
    client = _client(app, qr_case)
    first = _post(client, qr_case)
    assert first.status_code == 200
    assert len(calls) == 1

    operation = PosQrCreationRequest.query.one()
    payment = Payment.query.one()
    journal = critical_journal_store.get(
        operation_type="pos_qr",
        request_key="qr-test-key",
        company_id=qr_case["company"],
    )
    assert journal is not None
    assert journal["state"] == "confirmed"
    assert journal["external_created"] is True

    db.session.delete(operation)
    db.session.delete(payment)
    db.session.commit()

    replay = _post(_client(app, qr_case), qr_case)
    assert replay.status_code == 409
    assert replay.json["code"] == "pos_qr_journal_recovery_required"
    assert len(calls) == 1
    assert PosQrCreationRequest.query.count() == 0
    assert Payment.query.count() == 0
    preserved = critical_journal_store.get(
        operation_type="pos_qr",
        request_key="qr-test-key",
        company_id=qr_case["company"],
    )
    assert preserved["state"] == "confirmed"
    assert preserved["external_created"] is True


def test_confirmed_journal_is_never_downgraded_by_stale_local_state(app, qr_case, monkeypatch):
    from sales import _pos_qr_request_result

    monkeypatch.setattr(
        MercadoPagoService,
        "create_pos_checkout_preference",
        lambda self, **kwargs: {
            "id": "pref-confirmed",
            "init_point": "https://mercadopago.test/pref-confirmed",
        },
    )
    client = _client(app, qr_case)
    assert _post(client, qr_case).status_code == 200
    operation = PosQrCreationRequest.query.one()
    payment = Payment.query.one()
    operation.state = "uncertain"
    operation.response_json = None
    db.session.commit()

    with app.test_request_context():
        response, status = _pos_qr_request_result(
            operation,
            qr_case["company"],
            qr_case["user"],
            qr_case["branch"],
            operation.payload_hash,
        )
        assert status == 409
        assert response.get_json()["code"] == "pos_qr_journal_conflict"

    db.session.expire_all()
    journal = critical_journal_store.get(
        operation_type="pos_qr",
        request_key="qr-test-key",
        company_id=qr_case["company"],
    )
    assert journal["state"] == "confirmed"
    assert journal["external_created"] is True
    assert journal["external_id"] == payment.preference_id


def test_critical_journal_schema_verification_rejects_incomplete_table(monkeypatch):
    from services.critical_operation_journal_store import (
        CriticalJournalUnavailable,
        CriticalOperationJournalStore,
    )

    monkeypatch.delenv("CRITICAL_JOURNAL_DATABASE_URL", raising=False)
    store = CriticalOperationJournalStore(app_database_url="sqlite:///:memory:")
    try:
        store.ensure_schema()
        store.verify_schema()
        with store._engine.begin() as connection:
            connection.execute(text("DROP TABLE critical_operation_journal"))
            connection.execute(text(
                "CREATE TABLE critical_operation_journal (id INTEGER PRIMARY KEY)"
            ))
        with pytest.raises(CriticalJournalUnavailable, match="incompleto"):
            store.verify_schema()
    finally:
        if store._engine is not None:
            store._engine.dispose()
