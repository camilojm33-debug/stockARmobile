import json
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

import pytest
from reportlab.platypus import Paragraph, Table

from services.fiscal.exceptions import FiscalAuthorizationError
from services.fiscal.pdf_service import build_fiscal_pdf


class _FakeDocument:
    def __init__(self, output, **kwargs):
        self.output = output
        self.story = None

    def build(self, story):
        self.story = story
        self.output.write(b"%PDF-fake-immutable-snapshot-test")


def _flowable_text(value):
    found = []
    if isinstance(value, Paragraph):
        found.append(value.text)
    elif isinstance(value, Table):
        for row in value._cellvalues:
            for cell in row:
                found.extend(_flowable_text(cell))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_flowable_text(item))
    return found


def test_fiscal_pdf_uses_persisted_invoice_snapshot_not_mutated_sale(monkeypatch):
    captured = {}

    class CaptureDoc(_FakeDocument):
        def __init__(self, output, **kwargs):
            super().__init__(output, **kwargs)
            captured["doc"] = self

    monkeypatch.setattr("services.fiscal.pdf_service.SimpleDocTemplate", CaptureDoc)
    snapshot = {
        "issuer": {
            "cuit": "30123456781",
            "legal_name": "Razón social al autorizar",
            "address": "Domicilio fiscal original 123",
            "iva_condition_id": 1,
            "city": "Resistencia",
            "province": "Chaco",
            "postal_code": "3500",
        },
        "receiver": {
            "legal_name": "Cliente original",
            "doc_type": 80,
            "doc_number": "20123456786",
            "iva_condition_id": 1,
            "address": "Domicilio receptor 456",
        },
        "presentation": {
            "lines": [{
                "description": "Producto autorizado original",
                "quantity": "2",
                "unit_price": "100.00",
                "discount": "10.00",
                "line_total": "190.00",
                "iva_treatment": "gravado",
                "iva_rate_id": 5,
                "price_includes_iva": False,
            }]
        },
        "FeDetReq": {
            "FECAEDetRequest": [{
                "CbteFch": datetime.now().strftime("%Y%m%d"),
                "ImpTotConc": "0.00",
                "ImpNeto": "190.00",
                "ImpOpEx": "0.00",
                "ImpIVA": "39.90",
                "ImpTrib": "0.00",
                "ImpTotal": "229.90",
                "CondicionIVAReceptorId": 1,
            }]
        },
    }
    document = SimpleNamespace(
        status="authorized",
        environment="homologacion",
        cae="70417054367476",
        cae_due_date=date(2026, 12, 15),
        request_payload_json=json.dumps(snapshot),
        issuer_cuit="30123456781",
        pos_number=3,
        cbte_tipo=1,
        cbte_number=51,
        receiver_doc_type=80,
        receiver_doc_number="20123456786",
        currency_code="PES",
        exchange_rate=Decimal("1"),
        total_amount=Decimal("229.90"),
        issued_at=datetime.now(),
    )
    company = SimpleNamespace(
        name="Mutated company name",
        legal_name="Mutated legal name",
        address="Mutated issuer address",
        city="Ciudad cambiada",
        province="Provincia cambiada",
        postal_code="9999",
    )
    sale = SimpleNamespace(
        customer="Cliente modificado después del CAE",
        fiscal_receiver_snapshot_json=json.dumps({"legal_name": "Receptor modificado"}),
        items=[SimpleNamespace(
            product=SimpleNamespace(name="Producto modificado después del CAE"),
            quantity=99,
            price=Decimal("9999.00"),
            discount=Decimal("0"),
            total_amount=Decimal("9999.00"),
        )],
    )

    output = build_fiscal_pdf(
        company=company,
        document=document,
        sale=sale,
        billing_config={"fiscal": {"legal_name": "Otro nombre"}},
    )

    assert output.read().startswith(b"%PDF")
    story_text = "\n".join(_flowable_text(captured["doc"].story))
    assert "Razón social al autorizar" in story_text
    assert "Domicilio fiscal original 123" in story_text
    assert "Cliente original" in story_text
    assert "Domicilio receptor 456" in story_text
    assert "Producto autorizado original" in story_text
    assert "9999.00" not in story_text
    assert "Producto modificado después del CAE" not in story_text
    assert "Receptor modificado" not in story_text
    assert "Mutated legal name" not in story_text
    assert "DOCUMENTO DE PRUEBA - HOMOLOGACIÓN" in story_text


def test_fiscal_pdf_does_not_infer_missing_issuer_data_from_current_company(monkeypatch):
    captured = {}

    class CaptureDoc(_FakeDocument):
        def __init__(self, output, **kwargs):
            super().__init__(output, **kwargs)
            captured["doc"] = self

    monkeypatch.setattr("services.fiscal.pdf_service.SimpleDocTemplate", CaptureDoc)
    snapshot = {
        "issuer": {"legal_name": "Emisor original", "address": "Domicilio original", "iva_condition_id": 1, "city": None},
        "receiver": {"legal_name": "Cliente", "doc_type": 99, "doc_number": "0", "iva_condition_id": 5},
        "presentation": {"lines": [{"description": "Producto", "quantity": "1", "unit_price": "100", "line_total": "100"}]},
        "FeDetReq": {"FECAEDetRequest": [{"CbteFch": "20261201", "ImpTotal": "100"}]},
    }
    document = SimpleNamespace(status="authorized", environment="homologacion", cae="70417054367476", cae_due_date=date(2027, 1, 1), request_payload_json=json.dumps(snapshot), issuer_cuit="30123456781", pos_number=1, cbte_tipo=6, cbte_number=1, receiver_doc_type=99, receiver_doc_number="0", currency_code="PES", exchange_rate=Decimal("1"), total_amount=Decimal("100"), issued_at=datetime.now())
    company = SimpleNamespace(name="Nuevo nombre", city="Ciudad modificada", province="Provincia modificada", postal_code="9999")
    build_fiscal_pdf(company=company, document=document, sale=None, billing_config={})
    text = " ".join(_flowable_text(captured["doc"].story))
    assert "Ciudad modificada" not in text
    assert "Provincia modificada" not in text

    del snapshot["issuer"]["legal_name"]
    document.request_payload_json = json.dumps(snapshot)
    with pytest.raises(FiscalAuthorizationError, match="datos fiscales obligatorios del emisor"):
        build_fiscal_pdf(company=company, document=document, sale=None, billing_config={})


def test_fiscal_pdf_refuses_missing_line_snapshot(monkeypatch):
    document = SimpleNamespace(
        status="authorized",
        environment="homologacion",
        cae="70417054367476",
        request_payload_json=json.dumps({
            "FeDetReq": {"FECAEDetRequest": [{
                "CbteFch": datetime.now().strftime("%Y%m%d"),
                "ImpTotConc": "0",
                "ImpNeto": "1",
                "ImpOpEx": "0",
                "ImpIVA": "0",
                "ImpTrib": "0",
                "ImpTotal": "1",
            }]}
        }),
    )
    with pytest.raises(FiscalAuthorizationError, match="fotografía inmutable"):
        build_fiscal_pdf(
            company=SimpleNamespace(name="Comercio"),
            document=document,
            sale=SimpleNamespace(customer="Consumidor final", items=[]),
            billing_config={},
        )



def test_fiscal_credit_note_pdf_displays_associated_original_snapshot(monkeypatch):
    captured = {}

    class CaptureDoc(_FakeDocument):
        def __init__(self, output, **kwargs):
            super().__init__(output, **kwargs)
            captured["doc"] = self

    monkeypatch.setattr("services.fiscal.pdf_service.SimpleDocTemplate", CaptureDoc)
    monkeypatch.setattr("services.fiscal.pdf_service.Image", lambda *args, **kwargs: "qr-placeholder")
    monkeypatch.setattr("services.fiscal.pdf_service.create_qr_png", lambda *args, **kwargs: BytesIO(b"synthetic"))

    snapshot = {
        "issuer": {
            "legal_name": "Emisor original",
            "address": "Domicilio fiscal original",
            "iva_condition_id": 1,
        },
        "receiver": {
            "legal_name": "Cliente original",
            "doc_type": 80,
            "doc_number": "20123456786",
            "iva_condition_id": 1,
        },
        "presentation": {
            "lines": [{
                "description": "Ajuste por nota de crédito sobre Factura B 00007-00000004",
                "quantity": "1",
                "unit_price": "50.00",
                "discount": "0.00",
                "line_total": "50.00",
            }]
        },
        "FeDetReq": {
            "FECAEDetRequest": [{
                "CbteFch": "20261204",
                "ImpTotConc": "0.00",
                "ImpNeto": "50.00",
                "ImpOpEx": "0.00",
                "ImpIVA": "10.50",
                "ImpTrib": "0.00",
                "ImpTotal": "60.50",
                "CbtesAsoc": {"CbteAsoc": [{
                    "Tipo": 6,
                    "PtoVta": 7,
                    "Nro": 4,
                    "Cuit": "20123456786",
                    "CbteFch": "20261201",
                }]},
            }]
        },
    }
    document = SimpleNamespace(
        status="authorized",
        environment="homologacion",
        cae="70417054367476",
        cae_due_date=date(2026, 12, 15),
        request_payload_json=json.dumps(snapshot),
        issuer_cuit="30123456781",
        pos_number=3,
        cbte_tipo=8,
        cbte_number=51,
    )

    output = build_fiscal_pdf(
        company=SimpleNamespace(name="Empresa"),
        document=document,
        sale=None,
        billing_config={},
    )

    assert output.read().startswith(b"%PDF-fake")
    story_text = "\n".join(_flowable_text(captured["doc"].story))
    assert "NOTA DE CRÉDITO B" in story_text
    normalized_story_text = story_text.replace("<b>", "").replace("</b>", "")
    assert "Comprobante asociado: FACTURA B 00007-00000004" in normalized_story_text
    assert "CUIT 20123456786" in story_text
    assert "01/12/2026" in story_text


def test_fiscal_credit_note_pdf_refuses_missing_original_association(monkeypatch):
    snapshot = {
        "issuer": {"legal_name": "Emisor", "address": "Domicilio", "iva_condition_id": 1},
        "receiver": {"legal_name": "Cliente", "doc_type": 99, "doc_number": "0", "iva_condition_id": 5},
        "presentation": {"lines": [{"description": "Nota", "quantity": "1", "unit_price": "50", "line_total": "50"}]},
        "FeDetReq": {"FECAEDetRequest": [{
            "CbteFch": "20261204", "ImpTotConc": "0", "ImpNeto": "50",
            "ImpOpEx": "0", "ImpIVA": "0", "ImpTrib": "0", "ImpTotal": "50",
        }]},
    }
    document = SimpleNamespace(
        status="authorized", environment="homologacion", cae="70417054367476",
        cae_due_date=date(2026, 12, 15), request_payload_json=json.dumps(snapshot),
        issuer_cuit="30123456781", pos_number=3, cbte_tipo=8, cbte_number=51,
    )
    with pytest.raises(FiscalAuthorizationError, match="asociación fiscal única"):
        build_fiscal_pdf(
            company=SimpleNamespace(name="Empresa"),
            document=document,
            sale=None,
            billing_config={},
        )
