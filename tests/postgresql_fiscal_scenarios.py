"""Explicit PostgreSQL process-level fiscal concurrency validation.

Run directly with pytest against a disposable localhost database whose name
contains 'test'; the normal SQLite suite does not collect this module.
"""
import multiprocessing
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
                return {"FeCabResp": {"Cuit": 20123456786, "PtoVta": 1, "CbteTipo": 6, "CantReg": 1, "Resultado": "A"},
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
    for name in ("First company", "Second company"):
        company = Company(name=name, tax_id="20123456786", active=True)
        db.session.add(company)
        db.session.flush()
        connection = FiscalConnection(
            company_id=company.id, mode="own", environment="homologacion",
            issuer_cuit="20123456786", status="ready",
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
