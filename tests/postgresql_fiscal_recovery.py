"""PostgreSQL-only tests for safe recovery of interrupted fiscal issuance.

Run explicitly against a disposable local PostgreSQL database whose name contains
'test'. No test in this module contacts ARCA.
"""
import json
from decimal import Decimal

from app import Company, FiscalConnection, FiscalDocument, FiscalDocumentEvent, db
import services.fiscal.authorization_service as service


def _request():
    return {
        "FeCabReq": {"CantReg": 1, "PtoVta": 1, "CbteTipo": 6},
        "FeDetReq": {"FECAEDetRequest": [{
            "Concepto": 1, "DocTipo": 99, "DocNro": 0, "CbteDesde": 1,
            "CbteHasta": 1, "CbteFch": "20261130", "ImpTotal": "121",
            "ImpTotConc": "0", "ImpNeto": "100", "ImpOpEx": "0",
            "ImpIVA": "21", "ImpTrib": "0", "MonId": "PES", "MonCotiz": "1",
            "CondicionIVAReceptorId": 5,
            "Iva": {"AlicIva": [{"Id": 5, "BaseImp": "100", "Importe": "21"}]},
        }]},
    }


def _setup_pending_attempt():
    company = Company(name="Fiscal recovery test", tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id,
        mode="own",
        environment="homologacion",
        issuer_cuit=company.tax_id,
        status="ready",
        issuance_lock_key="recovery-key",
    )
    db.session.add(connection)
    db.session.flush()
    payload = _request()
    document = FiscalDocument(
        company_id=company.id,
        connection_id=connection.id,
        source_type="sale",
        source_id=321,
        idempotency_key="recovery-key",
        issuer_cuit=company.tax_id,
        environment="homologacion",
        cbte_tipo=6,
        pos_number=1,
        cbte_number=1,
        status="unknown",
        receiver_doc_type=99,
        receiver_doc_number="0",
        currency_code="PES",
        exchange_rate=Decimal("1"),
        total_amount=Decimal("121"),
        request_fingerprint="a" * 64,
        request_payload_json=json.dumps(payload),
    )
    db.session.add(document)
    db.session.commit()
    return company, connection, document


def _configure_recovery_dependencies(monkeypatch, company, connection):
    monkeypatch.setattr(
        service,
        "resolve_connection",
        lambda **kwargs: (company, connection),
    )
    monkeypatch.setattr(service, "load_credentials", lambda **kwargs: {})
    monkeypatch.setattr(
        service,
        "get_or_refresh_ticket",
        lambda *args, **kwargs: {"token": "test-token", "sign": "test-sign"},
    )


def test_recovery_refuses_to_act_while_another_process_holds_the_advisory_lock(app):
    assert db.engine.dialect.name == "postgresql"
    with app.app_context():
        company, connection, _document = _setup_pending_attempt()
        with service._postgres_issuance_process_guard(db.session, connection.id) as acquired:
            assert acquired is True
            result = service.FiscalAuthorizationService.recover_interrupted_issuance(
                db.session,
                company_id=company.id,
                actor_user_id=78,
            )
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            connection_id=connection.id,
            event_type="recovery_blocked_active_process",
        ).one()
        assert result["status"] == "process_active"
        assert connection.issuance_lock_key == "recovery-key"
        assert json.loads(event.details_json) == {
            "operator_user_id": 78,
            "process_active": True,
        }


def test_recovery_consults_arca_and_releases_only_after_matching_authorization(app, monkeypatch):
    assert db.engine.dialect.name == "postgresql"
    with app.app_context():
        company, connection, document = _setup_pending_attempt()
        _configure_recovery_dependencies(monkeypatch, company, connection)

        class FakeWSFE:
            def consult_document(self, **kwargs):
                requested = _request()["FeDetReq"]["FECAEDetRequest"][0]
                return {"ResultGet": {
                    **requested,
                    "PtoVta": 1,
                    "CbteTipo": 6,
                    "CbteDesde": 1,
                    "CbteHasta": 1,
                    "Resultado": "A",
                    "CodAutorizacion": "12345678901234",
                    "FchVto": "20261215",
                }}

        result = service.FiscalAuthorizationService.recover_interrupted_issuance(
            db.session,
            company_id=company.id,
            actor_user_id=79,
            wsfe_client_factory=lambda environment: FakeWSFE(),
        )
        db.session.refresh(document)
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            connection_id=connection.id,
            fiscal_document_id=document.id,
            event_type="recovery_confirmed_authorized",
        ).one()
        assert result["status"] == "authorized"
        assert document.status == "authorized"
        assert document.cae == "12345678901234"
        assert connection.issuance_lock_key is None
        assert json.loads(event.details_json)["operator_user_id"] == 79


def test_recovery_leaves_incomplete_consultation_unknown_and_locked(app, monkeypatch):
    assert db.engine.dialect.name == "postgresql"
    with app.app_context():
        company, connection, document = _setup_pending_attempt()
        _configure_recovery_dependencies(monkeypatch, company, connection)

        class FakeWSFE:
            def consult_document(self, **kwargs):
                return {"ResultGet": {"Resultado": "A", "CodAutorizacion": "12345678901234"}}

        result = service.FiscalAuthorizationService.recover_interrupted_issuance(
            db.session,
            company_id=company.id,
            actor_user_id=80,
            wsfe_client_factory=lambda environment: FakeWSFE(),
        )
        db.session.refresh(document)
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            connection_id=connection.id,
            fiscal_document_id=document.id,
            event_type="recovery_indeterminate",
        ).one()
        assert result["status"] == "unknown"
        assert document.status == "unknown"
        assert connection.issuance_lock_key == "recovery-key"
        assert json.loads(event.details_json)["operator_user_id"] == 80


def test_recovery_does_not_clear_a_lock_without_a_persisted_attempt(app, monkeypatch):
    assert db.engine.dialect.name == "postgresql"
    with app.app_context():
        company = Company(name="Missing fiscal attempt", tax_id="20123456786", active=True)
        db.session.add(company)
        db.session.flush()
        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit=company.tax_id,
            status="ready",
            issuance_lock_key="orphaned-key",
        )
        db.session.add(connection)
        db.session.commit()
        monkeypatch.setattr(service, "resolve_connection", lambda **kwargs: (company, connection))

        result = service.FiscalAuthorizationService.recover_interrupted_issuance(
            db.session,
            company_id=company.id,
            actor_user_id=81,
        )
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            connection_id=connection.id,
            event_type="recovery_missing_attempt",
        ).one()
        assert result["status"] == "unknown_missing_attempt"
        assert connection.issuance_lock_key == "orphaned-key"
        assert json.loads(event.details_json)["operator_user_id"] == 81
