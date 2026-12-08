"""Isolated ARCA protocol simulations for A/B/C and export E.

A/B/C exercise StockArMobile's real builder, authorization orchestration, persistence,
consultation comparison, QR and PDF code with a synthetic WSFEv1 client. No network
request is made and the CAE is deliberately fake. Factura C runs with a Monotributo
issuer fixture and verifies that IVA is not discriminated.

E is simulated against a test double for the WSFEXv1 contract; production integration
is covered separately. All CAEs and ARCA responses in this module are synthetic.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app import (
    Company,
    FiscalConnection,
    FiscalDocumentEvent,
    FiscalPointOfSale,
    db,
)
import services.fiscal.authorization_service as authorization_module
from services.fiscal.authorization_service import (
    FiscalAuthorizationService,
    _extract_result,
    _validate_consulted_document,
)
from services.fiscal.exceptions import FiscalAuthorizationError
from services.fiscal.invoice_builder import FiscalInvoiceBuilder
from services.fiscal.pdf_service import build_fiscal_pdf
from services.fiscal.qr_service import build_qr_data
from services.fiscal.wsfev1_client import validate_invoice_request


SYNTHETIC_CAE = "12345678901234"
SYNTHETIC_CAE_DUE = "20261215"
ISSUER_CUIT = "20123456786"
POS_NUMBER = 7


def _company_and_connection(*, issuer_iva_condition: int = 1):
    issuer_name = (
        "Empresa QA Monotributista"
        if issuer_iva_condition == 6
        else "Empresa QA Responsable Inscripto"
    )
    company = Company(
        name=issuer_name,
        active=True,
        tax_id=ISSUER_CUIT,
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

    db.session.add(FiscalPointOfSale(
        company_id=company.id,
        connection_id=connection.id,
        pos_number=POS_NUMBER,
        active=True,
    ))
    db.session.commit()
    return company, connection


def _sale_for_class(company, document_class: str):
    now = datetime.now(timezone.utc)
    if document_class == "A":
        receiver = {
            "legal_name": "Receptor QA Responsable Inscripto",
            "doc_type": 80,
            "doc_number": "30-12345678-1",
            "iva_condition_id": 1,
            "address": "Domicilio fiscal QA 123",
        }
        item = SimpleNamespace(
            fiscal_iva_treatment_snapshot="gravado",
            fiscal_iva_rate_id_snapshot=5,
            fiscal_price_includes_iva_snapshot=False,
            total_amount=Decimal("100.00"),
            price=Decimal("100.00"),
            quantity=1,
            discount=Decimal("0.00"),
            product=SimpleNamespace(name="Producto QA gravado neto"),
        )
        sale_tax = Decimal("21.00")
        total = Decimal("121.00")
        doc_type = "factura_a"
    elif document_class == "B":
        receiver = {
            "legal_name": "Consumidor Final QA",
            "doc_type": 99,
            "doc_number": "0",
            "iva_condition_id": 5,
            "address": "Domicilio QA",
        }
        item = SimpleNamespace(
            fiscal_iva_treatment_snapshot="gravado",
            fiscal_iva_rate_id_snapshot=5,
            fiscal_price_includes_iva_snapshot=True,
            total_amount=Decimal("121.00"),
            price=Decimal("121.00"),
            quantity=1,
            discount=Decimal("0.00"),
            product=SimpleNamespace(name="Producto QA precio final"),
        )
        sale_tax = Decimal("0.00")
        total = Decimal("121.00")
        doc_type = "factura_b"
    else:
        receiver = {
            "legal_name": "Consumidor Final QA",
            "doc_type": 99,
            "doc_number": "0",
            "iva_condition_id": 5,
            "address": "Domicilio QA",
        }
        item = SimpleNamespace(
            fiscal_iva_treatment_snapshot="gravado",
            fiscal_iva_rate_id_snapshot=None,
            fiscal_price_includes_iva_snapshot=None,
            total_amount=Decimal("121.00"),
            price=Decimal("121.00"),
            quantity=1,
            discount=Decimal("0.00"),
            product=SimpleNamespace(name="Producto QA Factura C sin IVA discriminado"),
        )
        sale_tax = Decimal("0.00")
        total = Decimal("121.00")
        doc_type = "factura_c"

    return SimpleNamespace(
        id={"A": 101, "B": 102, "C": 103}[document_class],
        company_id=company.id,
        branch_id=None,
        status="confirmada",
        requiere_comprobante=True,
        tipo_comprobante=doc_type,
        fiscal_snapshot_captured_at=now,
        fiscal_receiver_snapshot_json=json.dumps(receiver),
        date=now,
        tax=sale_tax,
        total_amount=total,
        items=[item],
    )


class _SyntheticWSFEv1:
    """Fake ARCA WSFEv1 with authorization and consultation responses."""

    def __init__(self, *, issuer_cuit: str, receiver_condition_id: int):
        self.issuer_cuit = issuer_cuit
        self.receiver_condition_id = receiver_condition_id
        self.request_count = 0
        self.authorized_detail = None
        self.last_request = None

    def receiver_iva_conditions(self, *, auth, document_class):
        assert auth["Cuit"] == self.issuer_cuit
        return {
            "ResultGet": {
                "Condicion": {
                    "Id": self.receiver_condition_id,
                    "Cmp_Clase": document_class,
                }
            }
        }

    def available_vat_rates(self, *, auth):
        assert auth["Cuit"] == self.issuer_cuit
        return {"ResultGet": {"IvaTipo": {"Id": 5}}}

    def last_authorized(self, *, auth, pos_number, cbte_tipo):
        assert auth["Cuit"] == self.issuer_cuit
        assert int(pos_number) == POS_NUMBER
        return {"CbteNro": 0}

    def request_cae(self, *, auth, payload):
        assert auth["Cuit"] == self.issuer_cuit
        self.request_count += 1
        self.last_request = payload
        header = payload["FeCabReq"]
        detail = dict(payload["FeDetReq"]["FECAEDetRequest"][0])
        detail.update({
            "Resultado": "A",
            "CAE": SYNTHETIC_CAE,
            "CAEFchVto": SYNTHETIC_CAE_DUE,
        })
        self.authorized_detail = {
            **detail,
            "PtoVta": int(header["PtoVta"]),
            "CbteTipo": int(header["CbteTipo"]),
            "CbteDesde": int(detail["CbteDesde"]),
            "CbteHasta": int(detail["CbteHasta"]),
            "CodAutorizacion": SYNTHETIC_CAE,
            "FchVto": SYNTHETIC_CAE_DUE,
        }
        return {
            "FeCabResp": {
                "Cuit": int(self.issuer_cuit),
                "PtoVta": int(header["PtoVta"]),
                "CbteTipo": int(header["CbteTipo"]),
                "CantReg": 1,
                "Resultado": "A",
            },
            "FeDetResp": {"FECAEDetResponse": detail},
        }

    def consult_document(self, *, auth, pos_number, cbte_tipo, cbte_number):
        assert auth["Cuit"] == self.issuer_cuit
        assert self.authorized_detail is not None
        assert int(pos_number) == self.authorized_detail["PtoVta"]
        assert int(cbte_tipo) == self.authorized_detail["CbteTipo"]
        assert int(cbte_number) == self.authorized_detail["CbteDesde"]
        return {"ResultGet": dict(self.authorized_detail)}


@pytest.mark.parametrize(
    ("document_class", "cbte_type", "receiver_condition", "issuer_condition"),
    [("A", 1, 1, 1), ("B", 6, 5, 1), ("C", 11, 5, 6)],
)
def test_a_b_c_simulated_full_stockarmobile_authorization_pdf_qr_and_consultation(
    app, monkeypatch, document_class, cbte_type, receiver_condition, issuer_condition
):
    """Exercise real A/B/C builder and persistence with a synthetic WSFEv1 peer."""
    company, connection = _company_and_connection(issuer_iva_condition=issuer_condition)
    sale = _sale_for_class(company, document_class)
    issuer_name = (
        "Empresa QA Monotributista"
        if issuer_condition == 6
        else "Empresa QA Responsable Inscripto"
    )
    fiscal_config = {
        "fiscal": {
            "iva_condition_id": issuer_condition,
            "legal_name": issuer_name,
            "fiscal_address": "Domicilio fiscal QA 456",
        }
    }
    payload = FiscalInvoiceBuilder.build(
        company=company,
        sale=sale,
        config=fiscal_config,
        pos_number=POS_NUMBER,
    )
    normalized = validate_invoice_request(payload)
    assert normalized["FeCabReq"]["CbteTipo"] == cbte_type
    fiscal_row = normalized["FeDetReq"]["FECAEDetRequest"][0]
    if document_class == "C":
        assert issuer_condition == 6
        assert fiscal_row["ImpNeto"] == Decimal("121.00")
        assert fiscal_row["ImpTotConc"] == Decimal("0.00")
        assert fiscal_row["ImpOpEx"] == Decimal("0.00")
        assert fiscal_row["ImpIVA"] == Decimal("0.00")
        assert "Iva" not in fiscal_row

    synthetic_wsfe = _SyntheticWSFEv1(
        issuer_cuit=connection.issuer_cuit,
        receiver_condition_id=receiver_condition,
    )
    monkeypatch.setattr(
        authorization_module, "resolve_connection",
        lambda **kwargs: (company, connection),
    )
    monkeypatch.setattr(
        authorization_module, "load_credentials",
        lambda **kwargs: {"certificate": "synthetic", "private_key": "synthetic"},
    )
    monkeypatch.setattr(
        authorization_module, "get_or_refresh_ticket",
        lambda *args, **kwargs: {"token": "synthetic-token", "sign": "synthetic-sign"},
    )

    document = FiscalAuthorizationService.authorize(
        db.session,
        company_id=company.id,
        pos_number=POS_NUMBER,
        cbte_tipo=cbte_type,
        payload=payload,
        idempotency_key=f"qa-simulation-{document_class.lower()}-{sale.id}",
        source_type="sale",
        source_id=sale.id,
        total_amount=sale.total_amount,
        wsfe_client_factory=lambda environment: synthetic_wsfe,
    )

    db.session.refresh(document)
    assert synthetic_wsfe.request_count == 1
    assert document.status == "authorized"
    assert document.environment == "homologacion"
    assert document.cbte_tipo == cbte_type
    assert document.pos_number == POS_NUMBER
    assert document.cbte_number == 1
    assert document.cae == SYNTHETIC_CAE
    assert str(document.cae_due_date) == "2026-12-15"
    assert document.total_amount == sale.total_amount
    if document_class == "C":
        assert document.cbte_tipo == 11
        assert document.status == "authorized"
        assert document.result_code == "A"

    approved_event = FiscalDocumentEvent.query.filter_by(
        company_id=company.id,
        fiscal_document_id=document.id,
        event_type="authorization_approved",
    ).one()
    assert approved_event is not None

    consulted = _extract_result(
        synthetic_wsfe.consult_document(
            auth={"Cuit": ISSUER_CUIT, "Token": "synthetic-token", "Sign": "synthetic-sign"},
            pos_number=POS_NUMBER,
            cbte_tipo=cbte_type,
            cbte_number=document.cbte_number,
        )
    )
    _validate_consulted_document(document, consulted)
    assert consulted["Resultado"] == "A"
    assert consulted["CodAutorizacion"] == SYNTHETIC_CAE

    qr = build_qr_data(document)
    assert qr["ver"] == 1
    assert qr["tipoCmp"] == cbte_type
    assert qr["ptoVta"] == POS_NUMBER
    assert qr["nroCmp"] == 1
    assert qr["codAut"] == int(SYNTHETIC_CAE)

    pdf = build_fiscal_pdf(
        company=company,
        document=document,
        sale=sale,
        billing_config={},
    )
    assert pdf.getvalue().startswith(b"%PDF")
    assert len(pdf.getvalue()) > 1000


class _SyntheticWSFEXv1:
    """Test-only model of the WSFEXv1 export contract; not production code."""

    def __init__(self):
        self.by_request_id = {}
        self.calls = 0

    @staticmethod
    def validate_request(auth: dict, cmp: dict):
        assert auth.get("Token") and auth.get("Sign") and auth.get("Cuit")
        required = (
            "Id", "Fecha_cbte", "Cbte_Tipo", "Punto_vta", "Cbte_nro",
            "Tipo_expo", "Permiso_existente", "Dst_cmp", "Cliente",
            "Domicilio_cliente", "Moneda_Id", "Imp_total", "Idioma_cbte",
            "Fecha_pago", "Items",
        )
        for field in required:
            assert field in cmp, f"falta campo WSFEX: {field}"
        assert int(cmp["Cbte_Tipo"]) == 19
        assert int(cmp["Tipo_expo"]) == 2  # Exportación de servicios
        assert cmp["Permiso_existente"] == ""  # servicio de exportación
        assert cmp.get("Cuit_pais_cliente") or cmp.get("Id_impositivo")
        assert len(cmp["Items"]) >= 1
        assert Decimal(str(cmp["Imp_total"])) == sum(
            (Decimal(str(item["Pro_total_item"])) for item in cmp["Items"]),
            Decimal("0.00"),
        )
        assert cmp.get("CanMisMonExt") in {"S", "N", None}

    def fex_authorize(self, *, auth: dict, cmp: dict):
        self.validate_request(auth, cmp)
        self.calls += 1
        request_id = int(cmp["Id"])
        if request_id in self.by_request_id:
            saved = dict(self.by_request_id[request_id])
            saved["Reproceso"] = "S"
        else:
            saved = {
                "Id": request_id,
                "Cuit": int(auth["Cuit"]),
                "Cae": SYNTHETIC_CAE,
                "Cbte_Tipo": int(cmp["Cbte_Tipo"]),
                "Punto_vta": int(cmp["Punto_vta"]),
                "Cbte_nro": int(cmp["Cbte_nro"]),
                "Fch_venc_Cae": SYNTHETIC_CAE_DUE,
                "Fch_cbte": cmp["Fecha_cbte"],
                "Resultado": "A",
                "Reproceso": "N",
                "Motivos_Obs": "",
            }
            self.by_request_id[request_id] = saved
        return {
            "FEXAuthorizeResult": {
                "FEXResultAuth": saved,
                "FEXErr": {"ErrCode": 0, "ErrMsg": ""},
                "FEXEvents": {"EventCode": 0, "EventMsg": ""},
            }
        }

    def fex_get_cmp(self, *, pos_number: int, cbte_type: int, cbte_number: int):
        for record in self.by_request_id.values():
            if (
                record["Punto_vta"] == int(pos_number)
                and record["Cbte_Tipo"] == int(cbte_type)
                and record["Cbte_nro"] == int(cbte_number)
            ):
                return {"FEXGetCMPResult": {"FEXResultGet": dict(record)}}
        raise AssertionError("comprobante de exportación sintético no encontrado")


def _synthetic_export_services_request():
    today = date.today().strftime("%Y%m%d")
    return {
        "Id": 20261206001,
        "Fecha_cbte": today,
        "Cbte_Tipo": 19,
        "Punto_vta": 9,  # punto de prueba WSFEX, no es el POS local de WSFEv1
        "Cbte_nro": 1,
        "Tipo_expo": 2,
        "Permiso_existente": "",
        "Dst_cmp": 840,  # código ficticio del fixture: debe resolverse por FEXGetPARAM_DST_Pais
        "Cliente": "Cliente exterior de simulación",
        "Id_impositivo": "TAX-ID-EXTERIOR-QA",
        "Domicilio_cliente": "100 Test Street, Test City",
        "Moneda_Id": "XQA",  # moneda sintética: en integración real se consulta FEXGetPARAM_MON
        "Moneda_ctz": Decimal("1.000000"),
        "CanMisMonExt": "N",
        "Imp_total": Decimal("100.00"),
        "Idioma_cbte": 2,
        "Fecha_pago": today,
        "Items": [{
            "Pro_codigo": "QA-SERVICE-001",
            "Pro_ds": "Servicio de exportación sintético",
            "Pro_qty": Decimal("1.000000"),
            "Pro_umed": 7,
            "Pro_precio_uni": Decimal("100.000000"),
            "Pro_bonificacion": Decimal("0.000000"),
            "Pro_total_item": Decimal("100.00"),
        }],
    }


def test_e_export_services_protocol_simulation_is_idempotent_and_consultable():
    """Simulate the WSFEXv1 contract without pretending the product integrates it."""
    adapter = _SyntheticWSFEXv1()
    auth = {"Token": "synthetic-token", "Sign": "synthetic-sign", "Cuit": ISSUER_CUIT}
    cmp = _synthetic_export_services_request()

    first = adapter.fex_authorize(auth=auth, cmp=cmp)["FEXAuthorizeResult"]["FEXResultAuth"]
    retry = adapter.fex_authorize(auth=auth, cmp=cmp)["FEXAuthorizeResult"]["FEXResultAuth"]
    consulted = adapter.fex_get_cmp(
        pos_number=cmp["Punto_vta"],
        cbte_type=cmp["Cbte_Tipo"],
        cbte_number=cmp["Cbte_nro"],
    )["FEXGetCMPResult"]["FEXResultGet"]

    assert first["Resultado"] == "A"
    assert first["Cbte_Tipo"] == 19
    assert first["Cae"] == SYNTHETIC_CAE
    assert first["Reproceso"] == "N"
    assert retry["Reproceso"] == "S"
    assert adapter.calls == 2
    assert consulted["Cae"] == first["Cae"]
    assert consulted["Fch_venc_Cae"] == first["Fch_venc_Cae"]
    assert consulted["Cbte_nro"] == first["Cbte_nro"]


def test_current_invoice_builder_blocks_e_instead_of_misrouting_to_wsfev1():
    """Monotributista export E requires WSFEXv1; current builder only supports A/B/C."""
    company = SimpleNamespace(
        id=4,
        tax_id=ISSUER_CUIT,
        timezone="America/Argentina/Buenos_Aires",
        name="Monotributista QA",
        address="Domicilio QA 123",
    )
    sale = SimpleNamespace(
        id=202,
        company_id=4,
        status="confirmada",
        requiere_comprobante=True,
        tipo_comprobante="factura_e",
        fiscal_snapshot_captured_at=datetime.now(timezone.utc),
        fiscal_receiver_snapshot_json=json.dumps({
            "legal_name": "Cliente exterior QA",
            "doc_type": 99,
            "doc_number": "0",
            "iva_condition_id": 5,
            "address": "100 Test Street",
        }),
        date=datetime.now(timezone.utc),
        tax=Decimal("0.00"),
        total_amount=Decimal("100.00"),
        items=[SimpleNamespace(
            fiscal_iva_treatment_snapshot="no_gravado",
            fiscal_iva_rate_id_snapshot=None,
            fiscal_price_includes_iva_snapshot=None,
            total_amount=Decimal("100.00"),
            price=Decimal("100.00"),
            quantity=1,
            discount=Decimal("0.00"),
            product=SimpleNamespace(name="Servicio exportado"),
        )],
    )
    with pytest.raises(FiscalAuthorizationError, match="Factura A, B o C compatible con WSFEv1"):
        FiscalInvoiceBuilder.build(
            company=company,
            sale=sale,
            config={"fiscal": {"iva_condition_id": 6, "legal_name": "Monotributista QA"}},
            pos_number=POS_NUMBER,
        )
