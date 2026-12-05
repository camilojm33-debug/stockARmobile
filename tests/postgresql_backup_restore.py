"""Seed and verify a synthetic PostgreSQL backup/restore exercise.

Run against disposable local databases with names containing "test" after
applying the complete Alembic chain. The credentials are synthetic and use a
test-only Fernet key; this script never contacts ARCA.
"""
import argparse
import base64
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import os
from pathlib import Path
import sys

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import (
    Branch,
    BusinessDocument,
    CashMovement,
    CashRegister,
    CashSession,
    Client,
    Company,
    FiscalConnection,
    FiscalCredential,
    FiscalDocument,
    FiscalDocumentEvent,
    Product,
    PurchaseItem,
    PurchaseOrder,
    Sale,
    SaleItem,
    Supplier,
    User,
    db,
)
from services.fiscal.credential_vault import decrypt_secret, encrypt_secret


MARKER = "Backup restore synthetic fixture"
QA_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b"StockArMobile PostgreSQL backup restore QA only").digest()
).decode("ascii")
os.environ["ARCA_CREDENTIALS_MASTER_KEY"] = QA_KEY
os.environ["ARCA_CREDENTIALS_KEY_VERSION"] = "v1"


def _assert_disposable_postgres():
    url = make_url(os.environ.get("DATABASE_URL", ""))
    if (
        url.get_backend_name() not in {"postgresql", "postgres"}
        or (url.host or "").lower() not in {"localhost", "127.0.0.1", "::1"}
        or "test" not in (url.database or "").lower()
    ):
        raise RuntimeError("Use DATABASE_URL de PostgreSQL local desechable con 'test' en el nombre.")


def seed():
    company = Company(name=MARKER, tax_id="20123456786", active=True)
    db.session.add(company)
    db.session.flush()
    user = User(
        username="backup-restore-qa",
        email="backup-restore-qa@example.invalid",
        password_hash="synthetic-not-a-login-hash",
        role="admin",
        active=True,
        company_id=company.id,
    )
    branch = Branch(
        company_id=company.id,
        name="Synthetic branch",
        code="restore-qa",
        active=True,
        is_default=True,
    )
    client = Client(
        name="Synthetic customer",
        fiscal_legal_name="Synthetic customer",
        fiscal_doc_type=99,
        fiscal_doc_number="0",
        company_id=company.id,
    )
    product = Product(
        barcode="restore-qa-item",
        name="Synthetic product",
        company_id=company.id,
        price=Decimal("121.00"),
        stock=7,
    )
    supplier = Supplier(name="Synthetic supplier", company_id=company.id)
    db.session.add_all([user, branch, client, product, supplier])
    db.session.flush()

    sale = Sale(
        customer=client.name,
        subtotal=Decimal("121.00"),
        total_amount=Decimal("121.00"),
        client_id=client.id,
        seller_id=user.id,
        company_id=company.id,
        branch_id=branch.id,
        fiscal_receiver_snapshot_json='{"synthetic":true}',
    )
    purchase = PurchaseOrder(
        supplier_id=supplier.id,
        company_id=company.id,
        branch_id=branch.id,
        subtotal=Decimal("80.00"),
        total_amount=Decimal("80.00"),
        status="recibida",
    )
    register = CashRegister(
        company_id=company.id,
        branch_id=branch.id,
        name="Synthetic register",
        code="restore-qa-register",
        is_default=True,
    )
    db.session.add_all([sale, purchase, register])
    db.session.flush()
    db.session.add_all([
        SaleItem(
            sale_id=sale.id,
            product_id=product.id,
            quantity=1,
            price=Decimal("121.00"),
            fiscal_iva_treatment_snapshot="gravado",
            fiscal_iva_rate_id_snapshot=5,
            fiscal_price_includes_iva_snapshot=True,
        ),
        PurchaseItem(
            purchase_order_id=purchase.id,
            product_id=product.id,
            quantity=2,
            unit_cost=Decimal("40.00"),
        ),
    ])
    cash_session = CashSession(
        user_id=user.id,
        company_id=company.id,
        branch_id=branch.id,
        cash_register_id=register.id,
        opening_amount=Decimal("100.00"),
        status="abierta",
    )
    db.session.add(cash_session)
    db.session.flush()
    db.session.add(CashMovement(
        session_id=cash_session.id,
        user_id=user.id,
        company_id=company.id,
        branch_id=branch.id,
        movement_type="ingreso",
        amount=Decimal("121.00"),
        description="Synthetic backup fixture",
    ))
    db.session.add(BusinessDocument(
        company_id=company.id,
        branch_id=branch.id,
        source_type="sale",
        source_id=sale.id,
        doc_type="presupuesto",
        pos_number="00001",
        seq_number=1,
        document_number="QA-00001",
        status="emitido",
        client_name=client.name,
        total_amount=Decimal("121.00"),
        emitted_by_user_id=user.id,
    ))

    connection = FiscalConnection(
        company_id=company.id,
        mode="own",
        environment="homologacion",
        issuer_cuit=company.tax_id,
        status="ready",
    )
    db.session.add(connection)
    db.session.flush()
    encrypted_certificate, version = encrypt_secret(b"synthetic-certificate-material")
    encrypted_private_key, _ = encrypt_secret(b"synthetic-private-key-material")
    db.session.add(FiscalCredential(
        company_id=company.id,
        connection_id=connection.id,
        encrypted_certificate=encrypted_certificate,
        encrypted_private_key=encrypted_private_key,
        key_version=version,
        certificate_fingerprint="synthetic-fingerprint",
        certificate_subject="CN=synthetic-only",
        certificate_cuit=company.tax_id,
        certificate_not_before=datetime.utcnow() - timedelta(days=1),
        certificate_not_after=datetime.utcnow() + timedelta(days=1),
    ))
    document = FiscalDocument(
        company_id=company.id,
        connection_id=connection.id,
        source_type="sale",
        source_id=sale.id,
        idempotency_key="backup-restore-qa-attempt",
        issuer_cuit=company.tax_id,
        environment="homologacion",
        cbte_tipo=6,
        pos_number=1,
        cbte_number=1,
        status="rejected",
        receiver_doc_type=99,
        receiver_doc_number="0",
        currency_code="PES",
        exchange_rate=Decimal("1"),
        total_amount=Decimal("121.00"),
        result_code="R",
        observations_json='{"synthetic":"rejected"}',
        request_payload_json='{"synthetic":true}',
        request_fingerprint="a" * 64,
        response_summary_json='{"synthetic":"ARCA response"}',
    )
    db.session.add(document)
    db.session.flush()
    event = FiscalDocumentEvent(
        company_id=company.id,
        connection_id=connection.id,
        fiscal_document_id=document.id,
        event_type="backup_restore_qa",
        summary="Synthetic fiscal audit event",
        details_json='{"synthetic":true}',
    )
    db.session.add(event)
    db.session.commit()
    print(f"Seeded synthetic fixture: company_id={company.id}, fiscal_document_id={document.id}")


def verify():
    company = Company.query.filter_by(name=MARKER).one()
    user = User.query.filter_by(username="backup-restore-qa", company_id=company.id).one()
    branch = Branch.query.filter_by(company_id=company.id, code="restore-qa").one()
    client = Client.query.filter_by(company_id=company.id, name="Synthetic customer").one()
    product = Product.query.filter_by(company_id=company.id, barcode="restore-qa-item").one()
    sale = Sale.query.filter_by(company_id=company.id, client_id=client.id).one()
    assert sale.items[0].product_id == product.id
    purchase = PurchaseOrder.query.filter_by(company_id=company.id).one()
    assert purchase.items[0].product_id == product.id
    assert purchase.supplier.company_id == company.id
    cash_session = CashSession.query.filter_by(company_id=company.id).one()
    assert cash_session.user_id == user.id and cash_session.branch_id == branch.id
    assert CashMovement.query.filter_by(session_id=cash_session.id).count() == 1
    assert BusinessDocument.query.filter_by(company_id=company.id, source_id=sale.id).count() == 1

    connection = FiscalConnection.query.filter_by(company_id=company.id).one()
    credential = FiscalCredential.query.filter_by(company_id=company.id).one()
    assert decrypt_secret(credential.encrypted_certificate, credential.key_version) == b"synthetic-certificate-material"
    assert decrypt_secret(credential.encrypted_private_key, credential.key_version) == b"synthetic-private-key-material"
    document = FiscalDocument.query.filter_by(company_id=company.id).one()
    assert document.status == "rejected" and document.request_fingerprint == "a" * 64
    event = FiscalDocumentEvent.query.filter_by(fiscal_document_id=document.id).one()
    assert event.event_type == "backup_restore_qa"

    with db.engine.connect() as conn:
        head = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert head == "20261204_01_fiscal_tenant_fk", f"Unexpected Alembic head: {head}"
    indexes = {index["name"] for index in inspect(db.engine).get_indexes("fiscal_documents")}
    assert "uq_fiscal_document_active_number" in indexes
    triggers = {
        row[0]
        for row in db.session.execute(text(
            "SELECT tgname FROM pg_trigger "
            "WHERE NOT tgisinternal AND tgrelid IN "
            "('fiscal_documents'::regclass, 'fiscal_document_events'::regclass)"
        )).all()
    }
    assert {
        "trg_fiscal_documents_history_guard",
        "trg_fiscal_document_events_append_only",
    } <= triggers

    for statement in (
        text("DELETE FROM fiscal_documents WHERE id = :id"),
        text("UPDATE fiscal_document_events SET summary = 'mutated' WHERE id = :id"),
    ):
        try:
            db.session.execute(statement, {"id": document.id if "fiscal_documents" in str(statement) else event.id})
            db.session.commit()
        except DBAPIError:
            db.session.rollback()
        else:
            raise AssertionError(f"Fiscal immutability trigger did not reject: {statement}")

    assert FiscalDocument.query.filter_by(id=document.id).count() == 1
    assert FiscalDocumentEvent.query.filter_by(id=event.id, summary=event.summary).count() == 1
    print(
        "Verified synthetic commercial/fiscal relationships, encrypted credential recovery, "
        "Alembic head, fiscal index, and immutable-history triggers."
    )


if __name__ == "__main__":
    _assert_disposable_postgres()
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("seed", "verify"))
    stage = parser.parse_args().stage
    with __import__("app").app.app_context():
        seed() if stage == "seed" else verify()
