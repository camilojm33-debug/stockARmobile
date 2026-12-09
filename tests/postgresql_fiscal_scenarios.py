"""Explicit PostgreSQL process-level fiscal concurrency validation.

Run directly with pytest against a disposable localhost database whose name
contains 'test'; the normal SQLite suite does not collect this module.
"""
import multiprocessing
from datetime import date
from decimal import Decimal

import pytest

from sqlalchemy import text

from app import Company, FiscalConnection, FiscalDocument, FiscalPointOfSale, db


def _payload():
    return {
        "FeCabReq": {"CantReg": 1, "PtoVta": 1, "CbteTipo": 6},
        "FeDetReq": {"FECAEDetRequest": [{
            "Concepto": 1, "DocTipo": 99, "DocNro": 0, "CbteDesde": 1,
            "CbteHasta": 1, "CbteFch": "20261130", "ImpTotal": "121",
            "ImpTotConc": "0", "ImpNeto": "100", "ImpOpEx": "0", "ImpIVA": "21",
            "ImpTrib": "0", "MonId": "PES", "MonCotiz": "1",
            "CondicionIVAReceptorId": 5,
            "Iva": {"AlicIva": [{"Id": 5, "BaseImp": "100", "Importe": "21"}]},
        }]},
    }


def _worker(app, company_id, key, entered, release, queue):
    import services.fiscal.authorization_service as service
    from services.fiscal.exceptions import FiscalAuthorizationUnknown

    with app.app_context():
        db.engine.dispose()
        service.resolve_connection = lambda **kwargs: (
            db.session.get(Company, company_id),
            FiscalConnection.query.filter_by(company_id=company_id).one(),
        )
        service.load_credentials = lambda **kwargs: {}
        service.get_or_refresh_ticket = lambda *args, **kwargs: {"token": "test", "sign": "test"}

        class FakeWSFE:
            def receiver_iva_conditions(self, **kwargs):
                return {"ResultGet": {"Id": 5, "Cmp_Clase": "B"}}

            def available_vat_rates(self, **kwargs):
                return {"ResultGet": {"Id": 5}}

            def last_authorized(self, **kwargs):
                return {"CbteNro": 0}

            def request_cae(self, **kwargs):
                entered.set()
                if not release.wait(20):
                    raise TimeoutError("test synchronization timed out")
                return {"FeCabResp": {"Cuit": int(db.session.get(Company, company_id).tax_id), "PtoVta": 1, "CbteTipo": 6, "CantReg": 1, "Resultado": "A"},
                        "FeDetResp": {"FECAEDetResponse": {
                    "Concepto": 1, "DocTipo": 99, "DocNro": 0, "CbteDesde": 1,
                    "CbteHasta": 1, "CbteFch": "20261130",
                    "Resultado": "A", "CAE": "12345678901234", "CAEFchVto": "20261215",
                }}}

            def consult_document(self, **kwargs):
                return {}

        try:
            result = service.FiscalAuthorizationService.authorize(
                db.session, company_id=company_id, pos_number=1, cbte_tipo=6,
                payload=_payload(), idempotency_key=key, source_id=123,
                total_amount=Decimal("121"), wsfe_client_factory=lambda env: FakeWSFE(),
            )
            queue.put((key, result.status))
        except FiscalAuthorizationUnknown:
            queue.put((key, "unknown"))
        except Exception as exc:
            queue.put((key, f"error:{type(exc).__name__}:{exc}"))
        finally:
            db.session.remove()
            db.engine.dispose()


@pytest.mark.parametrize("second_key", ["same", "different"])
def test_simultaneous_processes_do_not_send_duplicate_invoice(app, second_key):
    assert db.engine.dialect.name == "postgresql", "Run this module only against disposable PostgreSQL"
    company = Company(name="Concurrent fiscal test", tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id, mode="own", environment="homologacion",
        issuer_cuit="20123456786", status="ready",
    )
    db.session.add(connection)
    db.session.flush()
    db.session.add(FiscalPointOfSale(company_id=company.id, connection_id=connection.id, pos_number=1, active=True))
    db.session.commit()
    company_id = company.id

    ctx = multiprocessing.get_context("fork")
    entered, release, queue = ctx.Event(), ctx.Event(), ctx.Queue()
    first = ctx.Process(target=_worker, args=(app, company_id, "same", entered, release, queue))
    second = ctx.Process(target=_worker, args=(app, company_id, second_key, entered, release, queue))
    try:
        first.start()
        assert entered.wait(20), "First process did not reach CAE request"
        second.start()
        assert queue.get(timeout=20) == (second_key, "unknown")
        release.set()
        assert queue.get(timeout=20) == ("same", "authorized")
        first.join(20)
        second.join(20)
        assert first.exitcode == 0 and second.exitcode == 0
    finally:
        release.set()
        for process in (first, second):
            if process.is_alive():
                process.terminate()
                process.join(5)

    db.session.expire_all()
    documents = FiscalDocument.query.filter_by(company_id=company_id).all()
    assert len(documents) == 1
    assert documents[0].status == "authorized"
    assert documents[0].cbte_number == 1


def test_locked_read_refreshes_connection_loaded_before_another_transaction(app):
    from services.fiscal.authorization_service import FiscalAuthorizationService
    from services.fiscal.exceptions import FiscalAuthorizationUnknown

    assert db.engine.dialect.name == "postgresql"
    company = Company(name="Stale fiscal lock test", tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id, mode="own", environment="homologacion",
        issuer_cuit="20123456786", status="ready",
    )
    db.session.add(connection)
    db.session.commit()
    company_id, connection_id = company.id, connection.id
    assert connection.issuance_lock_key is None

    with db.engine.begin() as other:
        other.execute(text("UPDATE fiscal_connections SET issuance_lock_key=:key WHERE id=:id"),
                      {"key": "other-process", "id": connection_id})

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalAuthorizationService._acquire_issuance_lock(
            db.session, company_id=company_id, connection_id=connection_id,
            idempotency_key="new-process",
        )
    db.session.rollback()
    db.session.refresh(connection)
    assert connection.issuance_lock_key == "other-process"


def test_different_companies_issue_independently(app):
    assert db.engine.dialect.name == "postgresql"
    ids = []
    for name, cuit in (("First company", "20123456786"), ("Second company", "30765432109")):
        company = Company(name=name, tax_id=cuit, active=True)
        db.session.add(company)
        db.session.flush()
        connection = FiscalConnection(
            company_id=company.id, mode="own", environment="homologacion",
            issuer_cuit=cuit, status="ready",
        )
        db.session.add(connection)
        db.session.flush()
        db.session.add(FiscalPointOfSale(company_id=company.id, connection_id=connection.id, pos_number=1, active=True))
        ids.append(company.id)
    db.session.commit()

    ctx = multiprocessing.get_context("fork")
    first_entered, first_release, second_entered, second_release = (ctx.Event() for _ in range(4))
    queue = ctx.Queue()
    processes = [
        ctx.Process(target=_worker, args=(app, ids[0], "first", first_entered, first_release, queue)),
        ctx.Process(target=_worker, args=(app, ids[1], "second", second_entered, second_release, queue)),
    ]
    try:
        processes[0].start()
        assert first_entered.wait(20)
        processes[1].start()
        assert second_entered.wait(20), "Another company was blocked by the first"
        second_release.set()
        assert queue.get(timeout=20) == ("second", "authorized")
        first_release.set()
        assert queue.get(timeout=20) == ("first", "authorized")
        for process in processes:
            process.join(20)
            assert process.exitcode == 0
    finally:
        first_release.set()
        second_release.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(5)


def test_same_issuer_across_companies_cannot_issue_concurrently(app):
    assert db.engine.dialect.name == "postgresql"
    ids = []
    for name in ("Shared issuer first", "Shared issuer second"):
        company = Company(name=name, tax_id="20123456786", active=True)
        db.session.add(company)
        db.session.flush()
        connection = FiscalConnection(company_id=company.id, mode="own", environment="homologacion", issuer_cuit=company.tax_id, status="ready")
        db.session.add(connection)
        db.session.flush()
        db.session.add(FiscalPointOfSale(company_id=company.id, connection_id=connection.id, pos_number=1, active=True))
        ids.append(company.id)
    db.session.commit()
    ctx = multiprocessing.get_context("fork")
    first_entered, first_release, second_entered, second_release = (ctx.Event() for _ in range(4))
    queue = ctx.Queue()
    processes = [
        ctx.Process(target=_worker, args=(ids_app, company_id, key, entered, release, queue))
        for ids_app, company_id, key, entered, release in (
            (app, ids[0], "first", first_entered, first_release),
            (app, ids[1], "second", second_entered, second_release),
        )
    ]
    try:
        processes[0].start()
        assert first_entered.wait(20)
        processes[1].start()
        assert queue.get(timeout=20) == ("second", "unknown")
        assert not second_entered.is_set()
        first_release.set()
        assert queue.get(timeout=20) == ("first", "authorized")
        for process in processes:
            process.join(20)
            assert process.exitcode == 0
    finally:
        first_release.set()
        second_release.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(5)


def test_same_issuer_does_not_reuse_another_tenants_unresolved_number(app):
    companies = [Company(name="Shared issuer pending", tax_id="20123456786", active=True), Company(name="Shared issuer next", tax_id="20123456786", active=True)]
    db.session.add_all(companies)
    db.session.flush()
    connections = [FiscalConnection(company_id=company.id, mode="own", environment="homologacion", issuer_cuit=company.tax_id, status="ready") for company in companies]
    db.session.add_all(connections)
    db.session.flush()
    db.session.add(FiscalPointOfSale(company_id=companies[1].id, connection_id=connections[1].id, pos_number=1, active=True))
    db.session.add(FiscalDocument(company_id=companies[0].id, connection_id=connections[0].id, source_type="sale", source_id=123, idempotency_key="pending-first", issuer_cuit="20123456786", environment="homologacion", cbte_tipo=6, pos_number=1, cbte_number=1, status="unknown", total_amount=121, request_fingerprint="a" * 64))
    db.session.commit()
    ctx = multiprocessing.get_context("fork")
    entered, release, queue = ctx.Event(), ctx.Event(), ctx.Queue()
    process = ctx.Process(target=_worker, args=(app, companies[1].id, "second", entered, release, queue))
    try:
        process.start()
        assert queue.get(timeout=20) == ("second", "unknown")
        assert not entered.is_set()
        process.join(20)
        assert process.exitcode == 0
    finally:
        release.set()
        if process.is_alive():
            process.terminate()
            process.join(5)



def test_own_and_delegated_profiles_share_one_issuer_number_sequence(app):
    from sqlalchemy.exc import IntegrityError

    assert db.engine.dialect.name == "postgresql"
    company = Company(name="Dual profile issuer sequence", tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    own = FiscalConnection(
        company_id=company.id, mode="own", environment="homologacion",
        issuer_cuit=company.tax_id, status="ready", is_selected=True,
    )
    delegated = FiscalConnection(
        company_id=company.id, mode="delegated", environment="homologacion",
        issuer_cuit=company.tax_id, operator_cuit="30765432109",
        status="ready", is_selected=False,
        delegation_confirmed_at=__import__("datetime").datetime.utcnow(),
    )
    db.session.add_all([own, delegated])
    db.session.flush()
    db.session.add(FiscalDocument(
        company_id=company.id, connection_id=own.id,
        source_type="sale", source_id=1001, idempotency_key="own-profile-issued",
        issuer_cuit=company.tax_id, environment="homologacion",
        cbte_tipo=11, pos_number=3, cbte_number=1,
        status="authorized", total_amount=100,
        cae="12345678901234", cae_due_date=date(2026, 12, 15),
        result_code="A", request_fingerprint="a" * 64,
    ))
    db.session.commit()

    db.session.add(FiscalDocument(
        company_id=company.id, connection_id=delegated.id,
        source_type="sale", source_id=1002, idempotency_key="delegated-profile-duplicate",
        issuer_cuit=company.tax_id, environment="homologacion",
        cbte_tipo=11, pos_number=3, cbte_number=1,
        status="pending", total_amount=200,
        request_fingerprint="b" * 64,
    ))
    with pytest.raises(IntegrityError):
        db.session.flush()
    db.session.rollback()
    db.session.expire_all()
    assert FiscalDocument.query.filter_by(company_id=company.id).count() == 1


def test_concurrent_first_wsaa_ticket_uses_one_login(app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone
    from threading import Event, Lock
    from cryptography.fernet import Fernet
    from services.fiscal.connection_service import get_or_refresh_ticket
    from app import FiscalAuthTicket

    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    company = Company(name="Concurrent WSAA", tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(company_id=company.id, mode="own", environment="homologacion", issuer_cuit=company.tax_id, status="ready", service_name="wsfe")
    db.session.add(connection)
    db.session.commit()
    company_id, connection_id = company.id, connection.id
    entered, release, second_started = Event(), Event(), Event()
    calls = []
    calls_lock = Lock()

    class FakeWSAA:
        def login(self, **kwargs):
            with calls_lock:
                calls.append(True)
            entered.set()
            assert release.wait(20)
            return {"token": "synthetic", "sign": "synthetic", "expires_at": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)}

    def worker(is_second):
        with app.app_context():
            row = db.session.get(FiscalConnection, connection_id)
            if is_second:
                second_started.set()
            result = get_or_refresh_ticket(db.session, company_id=company_id, connection=row, credentials={"certificate_pem": b"synthetic", "private_key_pem": b"synthetic"}, wsaa_client=FakeWSAA())
            db.session.commit()
            db.session.remove()
            return result["token"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(worker, False)
        assert entered.wait(20)
        second = executor.submit(worker, True)
        assert second_started.wait(20)
        release.set()
        assert first.result(timeout=20) == "synthetic"
        assert second.result(timeout=20) == "synthetic"
    assert len(calls) == 1
    assert FiscalAuthTicket.query.filter_by(company_id=company_id, connection_id=connection_id).count() == 1


@pytest.mark.parametrize("kind", ["credential", "ticket", "point", "document", "event"])
def test_fiscal_foreign_keys_reject_cross_tenant_relationships(app, kind):
    from datetime import datetime, timedelta
    from sqlalchemy.exc import IntegrityError
    from app import FiscalAuthTicket, FiscalCredential, FiscalDocumentEvent

    companies = [Company(name="Tenant first", active=True), Company(name="Tenant second", active=True)]
    db.session.add_all(companies)
    db.session.flush()
    connection = FiscalConnection(company_id=companies[1].id, mode="own", environment="homologacion", issuer_cuit="20123456786", status="ready")
    db.session.add(connection)
    db.session.flush()
    stamp = datetime(2026, 1, 1)
    if kind == "credential":
        row = FiscalCredential(company_id=companies[0].id, connection_id=connection.id, encrypted_certificate=b"synthetic", encrypted_private_key=b"synthetic", key_version="v1", certificate_fingerprint="synthetic", certificate_subject="synthetic", certificate_cuit="20123456786", certificate_not_before=stamp, certificate_not_after=stamp + timedelta(days=1))
    elif kind == "ticket":
        row = FiscalAuthTicket(company_id=companies[0].id, connection_id=connection.id, environment="homologacion", service_name="wsfe", encrypted_token=b"synthetic", encrypted_sign=b"synthetic", key_version="v1", expires_at=stamp)
    elif kind == "point":
        row = FiscalPointOfSale(company_id=companies[0].id, connection_id=connection.id, pos_number=1, active=True)
    elif kind == "document":
        row = FiscalDocument(company_id=companies[0].id, connection_id=connection.id, source_type="sale", source_id=1, idempotency_key="synthetic", issuer_cuit="20123456786", environment="homologacion", cbte_tipo=6, pos_number=1, cbte_number=1, status="pending", total_amount=100, request_fingerprint="a" * 64)
    else:
        row = FiscalDocumentEvent(company_id=companies[0].id, connection_id=connection.id, event_type="synthetic", summary="synthetic")
    db.session.add(row)
    with pytest.raises(IntegrityError):
        db.session.flush()
    db.session.rollback()
