from datetime import datetime
from decimal import Decimal

from app import Company, FiscalConnection, FiscalDocument, Sale, db
from services.business_billing_service import BusinessBillingService


def test_arca_authorized_sale_is_not_shown_or_counted_as_pending(app):
    with app.app_context():
        now = datetime.utcnow().replace(microsecond=0)
        company = Company(
            name="ARCA billing status",
            active=True,
            tax_id="20123456786",
        )
        db.session.add(company)
        db.session.flush()

        connection = FiscalConnection(
            company_id=company.id,
            mode="own",
            environment="homologacion",
            issuer_cuit=company.tax_id,
            status="ready",
        )
        sale = Sale(
            company_id=company.id,
            date=now,
            status="confirmada",
            total_amount=Decimal("5200.00"),
            requiere_comprobante=True,
            comprobante_emitido=False,
            customer="Cliente de prueba",
        )
        db.session.add_all([connection, sale])
        db.session.flush()

        fiscal_document = FiscalDocument(
            company_id=company.id,
            connection_id=connection.id,
            source_type="sale",
            source_id=sale.id,
            idempotency_key=f"sale:{company.id}:{sale.id}:billing-status-test",
            issuer_cuit=connection.issuer_cuit,
            environment=connection.environment,
            cbte_tipo=11,
            pos_number=3,
            cbte_number=1,
            status="authorized",
            receiver_doc_type=96,
            receiver_doc_number="12345678",
            currency_code="PES",
            exchange_rate=Decimal("1"),
            total_amount=Decimal("5200.00"),
            cae="12345678901234",
            cae_due_date=now.date(),
            request_fingerprint="b" * 64,
            request_payload_json="{}",
            issued_at=now,
            authorized_at=now,
        )
        db.session.add(fiscal_document)
        db.session.commit()

        config = BusinessBillingService.default_config(company)
        rows = BusinessBillingService.list_documents(
            company.id,
            config,
            BusinessBillingService.parse_filter_values({}),
        )
        row = next(item for item in rows if item["source"] == "sale" and item["id"] == sale.id)

        assert row["status_key"] == "autorizado"
        assert row["status_badge"].label == "Autorizado"
        assert row["status_badge"].css_class == "text-bg-success"
        assert row["fiscal_status_key"] == "authorized"
        assert row["can_emit"] is False
        assert row["can_emit_fiscal"] is False

        pending_rows = BusinessBillingService.list_documents(
            company.id,
            config,
            BusinessBillingService.parse_filter_values({"status": "pendiente"}),
        )
        authorized_rows = BusinessBillingService.list_documents(
            company.id,
            config,
            BusinessBillingService.parse_filter_values({"status": "autorizado"}),
        )
        assert not any(item["source"] == "sale" and item["id"] == sale.id for item in pending_rows)
        assert any(item["source"] == "sale" and item["id"] == sale.id for item in authorized_rows)

        dashboard = BusinessBillingService.build_dashboard(company.id, config, now=now)
        # The sale is complete in the active homologation workflow, but test
        # invoices must not inflate real billed-revenue metrics.
        assert dashboard["pending_documents"] == 0
        assert dashboard["issued_count"] == 0
        assert dashboard["total_billed_month"] == 0.0



def test_arca_sale_issue_route_marks_legacy_sale_flag_only_after_persisted_authorization():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "company_billing.py").read_text(encoding="utf-8")
    start = source.index("def arca_fiscal_issue_sale(")
    end = source.index("\n\n@bp.post(\"/facturacion/arca/api/comprobantes/", start)
    route = source[start:end]

    assert "previous_authorized is not None" in route
    assert route.count("sale.comprobante_emitido = True") == 3
    assert route.count('document.status == "authorized" and not sale.comprobante_emitido') == 2
    assert "FiscalAuthorizationService.authorize(" in route
