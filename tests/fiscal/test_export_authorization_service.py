"""Synthetic, database-backed tests for WSFEXv1 authorization and reconciliation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app import (
    Company,
    FiscalConnection,
    FiscalDocument,
    FiscalDocumentEvent,
    FiscalExportPointOfSale,
    db,
)
import services.fiscal.export_authorization_service as export_auth_module
from services.fiscal.exceptions import FiscalAuthorizationError, FiscalAuthorizationUnknown
from services.fiscal.export_authorization_service import FiscalExportAuthorizationService


SYNTHETIC_CAE = "12345678901234"
SYNTHETIC_CAE_DUE = "20261215"
ISSUER_CUIT = "20123456786"

def _invoice_date():
    return datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).strftime("%Y%m%d")


def _quote_date():
    from datetime import timedelta
    value = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date() - timedelta(days=1)
    while value.weekday() >= 5:
        value -= timedelta(days=1)
    return value.strftime("%Y%m%d")


INVOICE_DATE = _invoice_date()
QUOTE_DATE = _quote_date()


def _setup_export_connection():
    company = Company(
        name="Proveedor de servicios WSFEX QA",
        active=True,
        tax_id=ISSUER_CUIT,
        address="Domicilio fiscal QA 123",
        timezone="America/Argentina/Buenos_Aires",
        preferences_json=json.dumps({
            "billing_business": {"fiscal": {"iva_condition_id": 1}}
        }),
    )
    db.session.add(company)
    db.session.flush()
    connection = FiscalConnection(
        company_id=company.id,
        mode="own",
        environment="homologacion",
        issuer_cuit=ISSUER_CUIT,
        status="ready",
    )
    db.session.add(connection)
    db.session.flush()
    db.session.add(FiscalExportPointOfSale(
        company_id=company.id,
        connection_id=connection.id,
        branch_id=None,
        pos_number=9,
        description="POS de exportación QA",
        active=True,
    ))
    db.session.commit()
    return company, connection


def _sale_payload(company):
    item = SimpleNamespace(
        quantity=Decimal("1.000000"),
        price=Decimal("100000.00"),
        total_amount=Decimal("100000.00"),
        product=SimpleNamespace(id=31, name="Servicio QA exportado", sku="QA-SVC-31"),
    )
    sale = SimpleNamespace(
        id=5501,
        company_id=company.id,
        branch_id=None,
        status="confirmada",
        requiere_comprobante=True,
        tipo_comprobante="factura_e",
        date=datetime.now(timezone.utc),
        total_amount=Decimal("100000.00"),
        items=[item],
    )
    from services.fiscal.export_invoice_builder import FiscalExportInvoiceBuilder
    return FiscalExportInvoiceBuilder.build_service_invoice(
        company=company,
        sale=sale,
        config={"fiscal": {
            "legal_name": "Proveedor WSFEX QA S.A.",
            "fiscal_address": "Domicilio fiscal QA 123",
            "iva_condition_id": 1,
        }},
        pos_number=9,
        export_data={
            "confirm_service_export": True,
            "buyer_name": "Comprador exterior QA",
            "buyer_address": "9 Test Lane, Test City",
            "foreign_tax_id": "TAX-EXT-5501",
            "destination_country_code": 840,
            "currency_code": "PES",
            "exchange_rate": "1.000000",
            "quote_date": QUOTE_DATE,
            "payment_method": "Transferencia bancaria",
            "payment_date": INVOICE_DATE,
            "language_code": 2,
            "unit_code": 7,
        },
    )


class _SyntheticWSFEXv1:
    def __init__(self, *, ambiguous=False, consultation_fails=False):
        self.ambiguous = ambiguous
        self.consultation_fails = consultation_fails
        self.request_count = 0
        self.consult_count = 0
        self.saved = None

    def last_request_id(self, *, auth):
        assert auth["Cuit"] == ISSUER_CUIT
        return 500

    def last_authorized(self, *, auth, pos_number, cbte_type):
        assert int(pos_number) == 9
        assert int(cbte_type) == 19
        return 0

    def available_countries(self, *, auth):
        return {"FEXResultGet": {"ClsFEXResponse_DST_pais": [
            {"DST_Codigo": "840", "DST_Ds": "Destino QA"}
        ]}}

    def available_units(self, *, auth):
        return {"FEXResultGet": {"ClsFEXResponse_UMed": [
            {"Umed_Id": 7, "Umed_Ds": "Unidad"}
        ]}}

    def available_languages(self, *, auth):
        return {"FEXResultGet": {"ClsFEXResponse_Idi": [
            {"Idi_Id": 2, "Idi_Ds": "Inglés"}
        ]}}

    def available_currencies(self, *, auth):
        return {"FEXResultGet": {"ClsFEXResponse_Mon": [
            {"Mon_Id": "PES", "Mon_Ds": "Pesos argentinos"},
            {"Mon_Id": "USD", "Mon_Ds": "Dólar estadounidense"},
        ]}}

    def available_currencies_with_quote(self, *, auth, quote_date):
        assert quote_date == QUOTE_DATE
        return {"FEXResultGet": {"ClsFEXResponse_Mon_CON_Cotizacion": [
            {"Mon_Id": "USD", "Mon_ctz": "1000.000000", "Fecha_ctz": QUOTE_DATE}
        ]}}

    def available_currency_quote(self, *, auth, currency_code, quote_date):
        assert currency_code == "USD"
        assert quote_date == f"{QUOTE_DATE[:4]}-{QUOTE_DATE[4:6]}-{QUOTE_DATE[6:]}"
        return {"FEXResultGet": {"Mon_ctz": "1000.000000", "Mon_fecha": QUOTE_DATE}}

    def _make_result(self, cmp, auth):
        return {
            "Id": int(cmp["Id"]),
            "Cuit": int(auth["Cuit"]),
            "Cae": SYNTHETIC_CAE,
            "Cbte_Tipo": int(cmp["Cbte_Tipo"]),
            "Punto_vta": int(cmp["Punto_vta"]),
            "Cbte_nro": int(cmp["Cbte_nro"]),
            "Fch_venc_Cae": SYNTHETIC_CAE_DUE,
            "Fch_cbte": cmp["Fecha_cbte"],
            "Resultado": "A",
            "Reproceso": "N",
            "Tipo_expo": int(cmp["Tipo_expo"]),
            "Permiso_existente": cmp.get("Permiso_existente", ""),
            "Dst_cmp": int(cmp["Dst_cmp"]),
            "Cliente": cmp["Cliente"],
            "Domicilio_cliente": cmp["Domicilio_cliente"],
            "Id_impositivo": cmp["Id_impositivo"],
            "Forma_pago": cmp.get("Forma_pago", ""),
            "CanMisMonExt": cmp.get("CanMisMonExt", ""),
            "Obs": cmp.get("Obs", ""),
            "Obs_comerciales": cmp.get("Obs_comerciales", ""),
            "Moneda_Id": cmp["Moneda_Id"],
            "Moneda_ctz": str(cmp["Moneda_ctz"]),
            "Imp_total": str(cmp["Imp_total"]),
            "Idioma_cbte": int(cmp["Idioma_cbte"]),
            "Fecha_pago": cmp["Fecha_pago"],
            "Items": cmp["Items"],
        }

    def request_cae(self, *, auth, cmp):
        self.request_count += 1
        self.saved = self._make_result(cmp, auth)
        if self.ambiguous:
            raise TimeoutError("synthetic timeout after request")
        return {"FEXResultAuth": {
            key: value for key, value in self.saved.items()
            if key in {
                "Id", "Cuit", "Cae", "Cbte_Tipo", "Punto_vta", "Cbte_nro",
                "Fch_venc_Cae", "Fch_cbte", "Resultado", "Reproceso",
            }
        }}

    def consult_document(self, *, auth, pos_number, cbte_type, cbte_number):
        self.consult_count += 1
        if self.consultation_fails or self.saved is None:
            raise RuntimeError("synthetic consultation unavailable")
        assert int(pos_number) == 9
        assert int(cbte_type) == 19
        assert int(cbte_number) == 1
        consultation = dict(self.saved)
        consultation.pop("Cuit", None)
        consultation["Cbte_tipo"] = consultation.pop("Cbte_Tipo")
        consultation["Cbt_nro"] = consultation.pop("Cbte_nro")
        consultation["Fecha_cbte"] = consultation.pop("Fch_cbte")
        return {"FEXGetCMPResult": {"FEXResultGet": consultation}}


def _patch_gateway(monkeypatch, company, connection, fake_client):
    monkeypatch.setattr(
        export_auth_module, "resolve_connection",
        lambda **kwargs: (company, connection),
    )
    monkeypatch.setattr(
        export_auth_module, "load_credentials",
        lambda **kwargs: {
            "certificate_pem": "synthetic-certificate",
            "private_key_pem": "synthetic-private-key",
            "fingerprint": "synthetic-fingerprint",
        },
    )
    monkeypatch.setattr(
        export_auth_module, "get_or_refresh_ticket",
        lambda *args, **kwargs: {
            "token": "synthetic-token",
            "sign": "synthetic-sign",
        },
    )
    monkeypatch.setattr(
        export_auth_module, "WSAAClient",
        lambda: SimpleNamespace(login=lambda **kwargs: None),
    )


def test_export_authorization_blocks_monotributista_even_if_called_without_builder(app, monkeypatch):
    company, connection = _setup_export_connection()
    company.preferences_json = json.dumps({
        "billing_business": {"fiscal": {"iva_condition_id": 6}}
    })
    db.session.commit()
    client = _SyntheticWSFEXv1()
    _patch_gateway(monkeypatch, company, connection, client)
    with pytest.raises(FiscalAuthorizationError, match="monotributista.*Comprobantes en línea"):
        FiscalExportAuthorizationService.authorize(
            db.session,
            company_id=company.id,
            pos_number=9,
            payload={"Cmp": {}},
            idempotency_key="qa-export-monotributista-5500",
            source_type="sale",
            source_id=5500,
            branch_id=None,
            wsfex_client_factory=lambda environment: client,
        )
    assert client.request_count == 0


def test_export_authorization_persists_and_approves_synthetic_factura_e(app, monkeypatch):
    company, connection = _setup_export_connection()
    payload = _sale_payload(company)
    client = _SyntheticWSFEXv1()
    _patch_gateway(monkeypatch, company, connection, client)

    document = FiscalExportAuthorizationService.authorize(
        db.session,
        company_id=company.id,
        pos_number=9,
        payload=payload,
        idempotency_key="qa-export-authorized-5501",
        source_type="sale",
        source_id=5501,
        branch_id=None,
        wsfex_client_factory=lambda environment: client,
    )
    db.session.refresh(document)
    assert document.status == "authorized"
    assert document.cbte_tipo == 19
    assert document.pos_number == 9
    assert document.cbte_number == 1
    assert document.cae == SYNTHETIC_CAE
    assert document.total_amount == Decimal("100000.00")
    assert client.request_count == 1
    assert FiscalDocumentEvent.query.filter_by(
        fiscal_document_id=document.id,
        event_type="export_authorization_approved",
    ).one()
    assert connection.issuance_lock_key is None

    same = FiscalExportAuthorizationService.authorize(
        db.session,
        company_id=company.id,
        pos_number=9,
        payload=payload,
        idempotency_key="qa-export-authorized-5501",
        source_type="sale",
        source_id=5501,
        branch_id=None,
        wsfex_client_factory=lambda environment: client,
    )
    assert same.id == document.id
    assert client.request_count == 1


def test_export_authorization_reconciles_an_ambiguous_response_without_resending(app, monkeypatch):
    company, connection = _setup_export_connection()
    payload = _sale_payload(company)
    client = _SyntheticWSFEXv1(ambiguous=True)
    _patch_gateway(monkeypatch, company, connection, client)

    document = FiscalExportAuthorizationService.authorize(
        db.session,
        company_id=company.id,
        pos_number=9,
        payload=payload,
        idempotency_key="qa-export-ambiguous-5502",
        source_type="sale",
        source_id=5502,
        branch_id=None,
        wsfex_client_factory=lambda environment: client,
    )
    assert document.status == "authorized"
    assert client.request_count == 1
    assert client.consult_count == 1


def test_unknown_export_attempt_remains_reconcilable_after_profile_becomes_monotributista(app, monkeypatch):
    company, connection = _setup_export_connection()
    payload = _sale_payload(company)
    client = _SyntheticWSFEXv1(ambiguous=True, consultation_fails=True)
    _patch_gateway(monkeypatch, company, connection, client)

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalExportAuthorizationService.authorize(
            db.session,
            company_id=company.id,
            pos_number=9,
            payload=payload,
            idempotency_key="qa-export-mono-reconcile-5504",
            source_type="sale",
            source_id=5504,
            branch_id=None,
            wsfex_client_factory=lambda environment: client,
        )

    document = FiscalDocument.query.filter_by(
        idempotency_key="qa-export-mono-reconcile-5504"
    ).one()
    assert document.status == "unknown"
    assert client.request_count == 1

    company.preferences_json = json.dumps({
        "billing_business": {"fiscal": {"iva_condition_id": 6}}
    })
    db.session.commit()
    client.consultation_fails = False

    reconciled = FiscalExportAuthorizationService.authorize(
        db.session,
        company_id=company.id,
        pos_number=9,
        payload=payload,
        idempotency_key="qa-export-mono-reconcile-5504",
        source_type="sale",
        source_id=5504,
        branch_id=None,
        wsfex_client_factory=lambda environment: client,
    )
    assert reconciled.status == "authorized"
    assert client.request_count == 1
    assert client.consult_count == 2


def test_export_authorization_keeps_unknown_attempt_blocked_when_consultation_fails(app, monkeypatch):
    company, connection = _setup_export_connection()
    payload = _sale_payload(company)
    client = _SyntheticWSFEXv1(ambiguous=True, consultation_fails=True)
    _patch_gateway(monkeypatch, company, connection, client)

    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalExportAuthorizationService.authorize(
            db.session,
            company_id=company.id,
            pos_number=9,
            payload=payload,
            idempotency_key="qa-export-unknown-5503",
            source_type="sale",
            source_id=5503,
            branch_id=None,
            wsfex_client_factory=lambda environment: client,
        )
    document = FiscalDocument.query.filter_by(idempotency_key="qa-export-unknown-5503").one()
    assert document.status == "unknown"
    with pytest.raises(FiscalAuthorizationUnknown):
        FiscalExportAuthorizationService.authorize(
            db.session,
            company_id=company.id,
            pos_number=9,
            payload=payload,
            idempotency_key="qa-export-unknown-5503",
            source_type="sale",
            source_id=5503,
            branch_id=None,
            wsfex_client_factory=lambda environment: client,
        )
    assert client.request_count == 1



def test_export_authorization_blocks_foreign_currency_until_bna_prior_business_day_rate_is_verified(app, monkeypatch):
    company, connection = _setup_export_connection()
    payload = _sale_payload(company)
    payload["Cmp"]["Moneda_Id"] = "USD"
    payload["Cmp"]["Moneda_ctz"] = "1000.000000"
    client = _SyntheticWSFEXv1()
    _patch_gateway(monkeypatch, company, connection, client)

    with pytest.raises(FiscalAuthorizationError, match="Banco Nación.*día hábil anterior"):
        FiscalExportAuthorizationService.authorize(
            db.session,
            company_id=company.id,
            pos_number=9,
            payload=payload,
            idempotency_key="qa-export-foreign-currency-blocked-5599",
            source_type="sale",
            source_id=5599,
            branch_id=None,
            wsfex_client_factory=lambda environment: client,
        )

    assert client.request_count == 0
    assert FiscalDocument.query.filter_by(
        idempotency_key="qa-export-foreign-currency-blocked-5599"
    ).first() is None
