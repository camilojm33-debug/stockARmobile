from datetime import datetime
from decimal import Decimal

import pytest

from app import Company, FiscalConnection, FiscalDocument, FiscalDocumentEvent, db
from services.fiscal.authorization_service import FiscalAuthorizationService
from services.fiscal.exceptions import FiscalAuthorizationUnknown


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
