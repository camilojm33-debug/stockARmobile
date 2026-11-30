from datetime import datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from app import Company, FiscalConnection, FiscalDocument, FiscalDocumentEvent, db
from services.fiscal.authorization_service import FiscalAuthorizationService, _last_authorized_number, _validate_consulted_document
from services.fiscal.exceptions import FiscalAuthorizationError, FiscalAuthorizationUnknown


def _pending_document(company, connection, *, source_id=1):
    document = FiscalDocument(
        company_id=company.id,
        connection_id=connection.id,
        source_type="sale",
        source_id=source_id,
        idempotency_key=f"sale:{company.id}:{source_id}:test",
        issuer_cuit=connection.issuer_cuit,
        environment=connection.environment,
        cbte_tipo=6,
        pos_number=1,
        cbte_number=1,
        status="pending",
        receiver_doc_type=99,
        receiver_doc_number="0",
        currency_code="PES",
        exchange_rate=Decimal("1"),
        total_amount=Decimal("121.00"),
        request_fingerprint="a" * 64,
        request_payload_json="{}",
    )
    db.session.add(document)
    db.session.flush()
    connection.issuance_lock_key = document.idempotency_key
    connection.issuance_lock_acquired_at = datetime.utcnow()
    db.session.flush()
    return document


def _tenant_connection(name):
    company = Company(name=name, active=True, tax_id="20123456786")
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id,
        mode="own",
        environment="homologacion",
        issuer_cuit="20123456786",
        status="ready",
    )
    db.session.add(connection)
    db.session.flush()
    return company, connection


def test_mark_authorized_persists_cae_due_date_event_and_releases_tenant_lock(app):
    with app.app_context():
        company, connection = _tenant_connection("ARCA authorized lifecycle")
        document = _pending_document(company, connection)

        FiscalAuthorizationService._mark_authorized(
            db.session,
            document,
            {
                "Resultado": "A",
                "CAE": "12345678901234",
                "CAEFchVto": "20261215",
                "Observaciones": {"Obs": [{"Code": 100, "Msg": "Autorizado"}]},
            },
        )

        db.session.refresh(document)
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            company_id=company.id,
            fiscal_document_id=document.id,
            event_type="authorization_approved",
        ).first()

        assert document.status == "authorized"
        assert document.cae == "12345678901234"
        assert str(document.cae_due_date) == "2026-12-15"
        assert document.authorized_at is not None
        assert connection.issuance_lock_key is None
        assert connection.issuance_lock_acquired_at is None
        assert event is not None
        assert "12345678901234" not in (event.details_json or "")


def test_invalid_cae_response_stays_unknown_and_keeps_lock_for_reconciliation(app):
    with app.app_context():
        company, connection = _tenant_connection("ARCA invalid authorization response")
        document = _pending_document(company, connection, source_id=2)

        with pytest.raises(FiscalAuthorizationUnknown, match="sin un CAE válido"):
            FiscalAuthorizationService._mark_authorized(
                db.session,
                document,
                {"Resultado": "A", "CAE": "1234", "CAEFchVto": "20261215"},
            )

        db.session.refresh(document)
        db.session.refresh(connection)
        event = FiscalDocumentEvent.query.filter_by(
            company_id=company.id,
            fiscal_document_id=document.id,
            event_type="authorization_response_invalid",
        ).first()

        assert document.status == "unknown"
        assert document.cae is None
        assert connection.issuance_lock_key == document.idempotency_key
        assert event is not None
        assert "CAE válido" in event.summary


@pytest.mark.parametrize("due_date", [None, "", "20261301", "20260230"])
def test_authorization_without_valid_cae_expiry_remains_unknown(app, due_date):
    company, connection = _tenant_connection("ARCA invalid expiry")
    document = _pending_document(company, connection)

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalAuthorizationService._mark_authorized(
            db.session, document,
            {"Resultado": "A", "CAE": "12345678901234", "CAEFchVto": due_date},
        )

    db.session.refresh(document)
    db.session.refresh(connection)
    assert document.status == "unknown"
    assert document.cae is None
    assert document.cae_due_date is None
    assert connection.issuance_lock_key == document.idempotency_key


def test_old_preflight_lock_is_not_stolen_from_an_active_request(app):
    company, connection = _tenant_connection("ARCA long preflight")
    connection.issuance_lock_key = "original"
    connection.issuance_lock_acquired_at = datetime.utcnow() - timedelta(minutes=11)
    db.session.commit()

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalAuthorizationService._acquire_issuance_lock(
            db.session, company_id=company.id, connection_id=connection.id,
            idempotency_key="other",
        )
    db.session.refresh(connection)
    assert connection.issuance_lock_key == "original"


@pytest.mark.parametrize("response", [{}, {"Errors": {"Err": {"Code": 1}}}, {"CbteNro": None}, {"CbteNro": "-1"}, {"CbteNro": True}])
def test_invalid_last_authorized_response_does_not_default_to_zero(response):
    with pytest.raises(FiscalAuthorizationError):
        _last_authorized_number(response)


def test_zero_is_valid_when_arca_explicitly_reports_no_previous_invoice():
    assert _last_authorized_number({"CbteNro": "0"}) == 0


def test_reconciliation_requires_arca_response_to_match_the_saved_request():
    request = {
        "Concepto": 1, "DocTipo": 99, "DocNro": 0, "CbteFch": "20261130",
        "ImpTotal": "121.00", "ImpTotConc": "0", "ImpNeto": "100",
        "ImpOpEx": "0", "ImpIVA": "21", "ImpTrib": "0",
        "MonId": "PES", "MonCotiz": "1",
    }
    document = SimpleNamespace(
        pos_number=1, cbte_tipo=6, cbte_number=7,
        request_payload_json=json.dumps({"FeDetReq": {"FECAEDetRequest": [request]}}),
    )
    result = {**request, "PtoVta": "1", "CbteTipo": "6", "CbteDesde": "7", "CbteHasta": "7"}
    _validate_consulted_document(document, result)
    for changed in ({"DocNro": "12345678"}, {"ImpTotal": "122"}, {"CbteDesde": "8"}, {"MonId": "DOL"}):
        with pytest.raises(FiscalAuthorizationUnknown, match="no coinciden"):
            _validate_consulted_document(document, {**result, **changed})
    del result["ImpIVA"]
    with pytest.raises(FiscalAuthorizationUnknown, match="incompletos"):
        _validate_consulted_document(document, result)
