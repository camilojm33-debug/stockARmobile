import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.fiscal.credit_debit_notes import FiscalCreditDebitNoteService
from services.fiscal.exceptions import FiscalAuthorizationError
from services.fiscal.wsfev1_client import validate_invoice_request


def _original(cbte_type=6):
    payload = {
        "FeCabReq": {"CantReg": 1, "PtoVta": 7, "CbteTipo": cbte_type},
        "FeDetReq": {"FECAEDetRequest": [{
            "Concepto": 1, "DocTipo": 99, "DocNro": 0,
            "CbteDesde": 4, "CbteHasta": 4, "CbteFch": "20261201",
            "ImpTotal": Decimal("121.00"), "ImpTotConc": Decimal("0.00"),
            "ImpNeto": Decimal("100.00"), "ImpOpEx": Decimal("0.00"),
            "ImpIVA": Decimal("21.00"), "ImpTrib": Decimal("0.00"),
            "MonId": "PES", "MonCotiz": Decimal("1.000000"),
            "CondicionIVAReceptorId": 5,
            **({"Iva": {"AlicIva": [{"Id": 5, "BaseImp": Decimal("100.00"), "Importe": Decimal("21.00")}]}}
               if cbte_type != 11 else {}),
        }]},
        "issuer": {"cuit": "20123456786", "legal_name": "Emisor de prueba", "address": "Domicilio de prueba", "iva_condition_id": 1},
        "receiver": {"legal_name": "Consumidor final", "doc_type": 99, "doc_number": "0", "iva_condition_id": 5},
    }
    return SimpleNamespace(
        id=91, company_id=8, connection_id=4, branch_id=2, source_type="sale",
        status="authorized", cae="12345678901234", environment="homologacion",
        issuer_cuit="20123456786", cbte_tipo=cbte_type, pos_number=7,
        cbte_number=4, receiver_doc_type=99, receiver_doc_number="0", total_amount=Decimal("121.00"), currency_code="PES",
        exchange_rate=Decimal("1"), request_payload_json=json.dumps(payload, default=str),
    )


def _amounts():
    return {
        "ImpTotal": "121.00", "ImpTotConc": "0.00", "ImpNeto": "100.00",
        "ImpOpEx": "0.00", "ImpIVA": "21.00", "ImpTrib": "0.00",
        "Iva": {"AlicIva": [{"Id": 5, "BaseImp": "100.00", "Importe": "21.00"}]},
    }


@pytest.mark.parametrize(
    ("kind", "original_type", "expected_type"),
    [
        ("debit", 1, 2), ("credit", 1, 3),
        ("debit", 6, 7), ("credit", 6, 8),
    ],
)
def test_note_payload_maps_original_invoice_type_and_associates_original(kind, original_type, expected_type):
    amounts = _amounts()
    payload = FiscalCreditDebitNoteService.build_payload(
        original_document=_original(original_type),
        kind=kind,
        amounts=amounts,
        issued_on=date(2026, 12, 4),
    )
    assert payload["FeCabReq"]["CbteTipo"] == expected_type
    detail = payload["FeDetReq"]["FECAEDetRequest"][0]
    associated = detail["CbtesAsoc"]["CbteAsoc"]
    assert associated == [{
        "Tipo": original_type, "PtoVta": 7, "Nro": 4,
        "Cuit": "20123456786", "CbteFch": "20261201",
    }]
    assert detail["CbteFch"] == "20261204"
    assert validate_invoice_request(payload)["FeCabReq"]["CbteTipo"] == expected_type


def test_note_payload_requires_authorized_original_with_cae():
    original = _original()
    original.status = "pending"
    with pytest.raises(FiscalAuthorizationError, match="autorizado"):
        FiscalCreditDebitNoteService.build_payload(
            original_document=original, kind="credit", amounts=_amounts(),
            issued_on=date(2026, 12, 4),
        )


def test_note_payload_rejects_credit_amount_above_original_total():
    amounts = _amounts()
    amounts["ImpTotal"] = "122"
    with pytest.raises(FiscalAuthorizationError, match="superar"):
        FiscalCreditDebitNoteService.build_payload(
            original_document=_original(), kind="credit", amounts=amounts,
            issued_on=date(2026, 12, 4),
        )


def test_note_payload_requires_full_explicit_tax_breakdown():
    with pytest.raises(FiscalAuthorizationError, match="Faltan importes"):
        FiscalCreditDebitNoteService.build_payload(
            original_document=_original(), kind="debit", amounts={"ImpTotal": "121"},
            issued_on=date(2026, 12, 4),
        )


def test_wsfe_validator_rejects_note_without_association():
    original = _original()
    source = json.loads(original.request_payload_json)
    payload = {
        "FeCabReq": {"CantReg": 1, "PtoVta": 7, "CbteTipo": 8},
        "FeDetReq": {"FECAEDetRequest": [source["FeDetReq"]["FECAEDetRequest"][0]]},
    }
    with pytest.raises(FiscalAuthorizationError, match="exactamente un comprobante"):
        validate_invoice_request(payload)


def test_wsfe_validator_rejects_association_with_different_invoice_class():
    payload = FiscalCreditDebitNoteService.build_payload(
        original_document=_original(6), kind="credit", amounts=_amounts(),
        issued_on=date(2026, 12, 4),
    )
    detail = payload["FeDetReq"]["FECAEDetRequest"][0]
    detail["CbtesAsoc"]["CbteAsoc"][0]["Tipo"] = 1
    with pytest.raises(FiscalAuthorizationError, match="misma clase"):
        validate_invoice_request(payload)



@pytest.mark.parametrize(
    ("kind", "original_type", "note_type"),
    [
        ("debit", 1, 2), ("credit", 1, 3),
        ("debit", 6, 7), ("credit", 6, 8),
    ],
)
def test_credit_debit_note_soap_xml_validates_against_official_wsfe_xsd(kind, original_type, note_type):
    from pathlib import Path
    import xml.etree.ElementTree as ET
    import xmlschema

    from services.fiscal.wsfev1_client import WSFEv1Client

    amounts = _amounts()
    payload = FiscalCreditDebitNoteService.build_payload(
        original_document=_original(original_type),
        kind=kind,
        amounts=amounts,
        issued_on=date(2026, 12, 4),
    )
    assert payload["FeCabReq"]["CbteTipo"] == note_type

    class FakeResponse:
        content = b"<Envelope><FECAESolicitarResult /></Envelope>"

        def raise_for_status(self):
            return None

    class FakeSession:
        def post(self, url, *, data, headers, timeout):
            self.body = data
            return FakeResponse()

    session = FakeSession()
    client = WSFEv1Client(environment="homologacion", session=session)
    client.request_cae(
        auth={"Token": "synthetic", "Sign": "synthetic", "Cuit": "20123456786"},
        payload=payload,
    )
    envelope = ET.fromstring(session.body)
    operation = envelope.find(".//{http://ar.gov.afip.dif.FEV1/}FECAESolicitar")
    assert operation is not None

    wsdl = ET.parse(Path(__file__).with_name("wsfev1_homologacion.wsdl"))
    schema_node = next(
        node for node in wsdl.iter()
        if node.tag == "{http://www.w3.org/2001/XMLSchema}schema"
    )
    schema_node.set("xmlns:s", "http://www.w3.org/2001/XMLSchema")
    schema_node.set("xmlns:tns", "http://ar.gov.afip.dif.FEV1/")
    schema = xmlschema.XMLSchema(ET.tostring(schema_node, encoding="unicode"))
    schema.validate(operation)



@pytest.mark.parametrize("kind", ["credit", "debit"])
def test_notes_for_original_c_invoice_remain_blocked_pending_official_clarification(kind):
    amounts = {
        "ImpTotal": "121.00", "ImpTotConc": "0.00", "ImpNeto": "121.00",
        "ImpOpEx": "0.00", "ImpIVA": "0.00", "ImpTrib": "0.00",
    }
    with pytest.raises(FiscalAuthorizationError, match="comprobantes C permanecen bloqueadas"):
        FiscalCreditDebitNoteService.build_payload(
            original_document=_original(11),
            kind=kind,
            amounts=amounts,
            issued_on=date(2026, 12, 4),
        )



def test_note_payload_rejects_non_sale_original_source():
    original = _original()
    original.source_type = "credit_note"
    with pytest.raises(FiscalAuthorizationError, match="facturas originales"):
        FiscalCreditDebitNoteService.build_payload(
            original_document=original,
            kind="credit",
            amounts=_amounts(),
            issued_on=date(2026, 12, 4),
        )



def test_adjustment_note_ui_is_admin_and_homologation_scoped():
    from pathlib import Path

    template = Path("templates/company_billing/business_billing.html").read_text(encoding="utf-8")
    assert "data-adjustment-note-form" in template
    assert "row.fiscal_document_environment == 'homologacion'" in template
    assert "row.fiscal_document_cbte_tipo in [1, 6]" in template
    assert "row.fiscal_note_unresolved" in template
    assert "reason_code" in template
    assert "confirm_no_external_adjustments" in template
    assert "Emitir nota en homologación" in template



def test_adjustment_note_route_does_not_mutate_undefined_original_sale_after_authorization():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "company_billing.py").read_text(encoding="utf-8")
    route_start = source.index("def arca_fiscal_issue_adjustment_note(")
    route_end = source.index("\n\n# ---------------------------------------------------------------------------", route_start)
    route = source[route_start:route_end]

    assert "FiscalCreditDebitNoteService.issue(" in route
    assert "document.status == \"authorized\"" in route
    assert "sale.comprobante_emitido" not in route
    assert "La nota es un documento fiscal independiente" in route
