"""WSFEXv1 runtime protocol, builder, and rendering tests.

Every CAE and ARCA response in this module is synthetic. Tests use fake HTTP
sessions/WSFEX peers and never contact ARCA or issue real fiscal documents.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from services.fiscal.exceptions import FiscalAuthorizationError
from services.fiscal.export_invoice_builder import FiscalExportInvoiceBuilder
from services.fiscal.export_authorization_service import _validate_export_parameter_catalogs
from services.fiscal.pdf_service import build_fiscal_pdf
from services.fiscal.qr_service import build_qr_data
from services.fiscal.wsfexv1_client import (
    WSFEX_NS,
    WSFEX_ENDPOINTS,
    WSFEXv1Client,
    extract_fex_block,
    validate_export_invoice_request,
)


SYNTHETIC_CAE = "12345678901234"
SYNTHETIC_CAE_DUE = "20261215"

def _today_invoice_date():
    return datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).strftime("%Y%m%d")


def _previous_business_day():
    from datetime import timedelta
    current = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date() - timedelta(days=1)
    while current.weekday() >= 5:
        current -= timedelta(days=1)
    return current.strftime("%Y%m%d")


INVOICE_DATE = _today_invoice_date()
QUOTE_DATE = _previous_business_day()


def _cmp(**overrides):
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    value = {
        "Id": 20261206001,
        "Fecha_cbte": today,
        "Cbte_Tipo": 19,
        "Punto_vta": 9,
        "Cbte_nro": 1,
        "Tipo_expo": 2,
        "Permiso_existente": "",
        "Dst_cmp": 840,
        "Cliente": "Cliente exterior QA",
        "Id_impositivo": "TAX-ID-QA",
        "Domicilio_cliente": "100 Test Street, Test City",
        "Moneda_Id": "USD",
        "Moneda_ctz": Decimal("1000.000000"),
        "Imp_total": Decimal("100.00"),
        "Forma_pago": "Transferencia bancaria",
        "Idioma_cbte": 2,
        "Fecha_pago": today,
        "Items": {"Item": [{
            "Pro_codigo": "QA-SERVICE-1",
            "Pro_ds": "Servicio QA",
            "Pro_qty": Decimal("1.000000"),
            "Pro_umed": 7,
            "Pro_precio_uni": Decimal("100.000000"),
            "Pro_bonificacion": Decimal("0.000000"),
            "Pro_total_item": Decimal("100.00"),
        }]},
    }
    value.update(overrides)
    return value


class _Response:
    def __init__(self, body):
        self.content = body.encode("utf-8")
        self.status_code = 200

    def raise_for_status(self):
        return None


class _Session:
    def __init__(self, body):
        self.body = body
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Response(self.body)


def test_wsfex_validator_accepts_service_export_and_requires_sequences_at_authorization():
    valid = validate_export_invoice_request(_cmp())
    assert valid["Cbte_Tipo"] == 19
    assert valid["Tipo_expo"] == 2
    assert valid["Permiso_existente"] == ""
    assert valid["Items"]["Item"][0]["Pro_umed"] == 7
    with pytest.raises(FiscalAuthorizationError, match="Id y Cbte_nro"):
        validate_export_invoice_request({key: value for key, value in _cmp().items() if key not in {"Id", "Cbte_nro"}}, require_sequence=True)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"Cbte_Tipo": 6}, "Factura E"),
        ({"Tipo_expo": 1}, "exportación de servicios"),
        ({"Fecha_pago": ""}, "Fecha_pago"),
        ({"Permiso_existente": "N"}, "Permiso_existente y Permisos"),
        ({"Permisos": [{"Permiso": "TEST"}]}, "no se admiten permisos aduaneros"),
        ({"Dst_cmp": 0}, "Dst_cmp"),
        ({"Moneda_Id": "USDD"}, "tres caracteres"),
        ({"Moneda_ctz": 0}, "Moneda_ctz"),
        ({"Moneda_ctz": Decimal("10000.000000")}, "máximo de 4 enteros"),
        ({"Id_impositivo": "X" * 51}, "supera el máximo de 50 caracteres"),
        ({"Imp_total": Decimal("100000000000.00")}, "máximo N13,2"),
        ({"Items": {"Item": []}}, "entre 1 y 9999"),
        ({"Imp_total": Decimal("101.00")}, "suma de Pro_total_item"),
        ({"Fecha_cbte": "20261340"}, "no es una fecha válida"),
        ({"Items": {"Item": [{**_cmp()["Items"]["Item"][0], "Pro_umed": 97}]}}, "unidad ARCA 97"),
    ],
)
def test_wsfex_validator_rejects_invalid_or_nonservice_payloads(overrides, message):
    with pytest.raises(FiscalAuthorizationError, match=message):
        validate_export_invoice_request(_cmp(**overrides))


def test_wsfex_validator_normalizes_nested_items_and_requires_payment_method():
    row = _cmp()["Items"]["Item"][0]
    normalized = validate_export_invoice_request(_cmp(Items={"Item": row}))
    assert normalized["Items"]["Item"][0]["Pro_ds"] == "Servicio QA"
    with pytest.raises(FiscalAuthorizationError, match="Forma_pago"):
        validate_export_invoice_request(_cmp(Items={"Item": row}, Forma_pago=""))


def test_last_authorized_nests_pos_and_type_inside_auth():
    client = WSFEXv1Client(environment="homologacion", session=_Session("<x/>"))
    captured = {}
    client._checked_call = lambda method, arguments=None: captured.update({
        "method": method, "arguments": arguments
    }) or {"FEXResult_LastCMP": {"Cbte_nro": 3}}

    assert client.last_authorized(
        auth={"Token": "t", "Sign": "s", "Cuit": "20123456786"},
        pos_number=9,
        cbte_type=19,
    ) == 3
    assert captured["method"] == "FEXGetLast_CMP"
    assert captured["arguments"]["Auth"]["Pto_venta"] == 9
    assert captured["arguments"]["Auth"]["Cbte_Tipo"] == 19
    assert "Pto_venta" not in captured["arguments"]
    assert "Cbte_Tipo" not in captured["arguments"]


def test_wsfex_soap_client_uses_separate_endpoint_namespace_and_unwraps_response():
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
      <soap:Body>
        <FEXAuthorizeResponse xmlns="{WSFEX_NS}">
          <FEXAuthorizeResult>
            <FEXResultAuth>
              <Id>20261206001</Id><Cuit>20123456786</Cuit><Cae>{SYNTHETIC_CAE}</Cae>
              <Cbte_Tipo>19</Cbte_Tipo><Punto_vta>9</Punto_vta><Cbte_nro>1</Cbte_nro>
              <Fch_venc_Cae>{SYNTHETIC_CAE_DUE}</Fch_venc_Cae><Fch_cbte>20261206</Fch_cbte>
              <Resultado>A</Resultado><Reproceso>N</Reproceso>
            </FEXResultAuth>
            <FEXErr><ErrCode>0</ErrCode><ErrMsg></ErrMsg></FEXErr>
          </FEXAuthorizeResult>
        </FEXAuthorizeResponse>
      </soap:Body>
    </soap:Envelope>"""
    session = _Session(xml)
    client = WSFEXv1Client(environment="homologacion", session=session)
    response = client.request_cae(
        auth={"Token": "synthetic", "Sign": "synthetic", "Cuit": "20123456786"},
        cmp=_cmp(),
    )
    result = extract_fex_block(response, "FEXResultAuth")
    assert result["Cae"] == SYNTHETIC_CAE
    assert session.calls[0][0] == WSFEX_ENDPOINTS["homologacion"]
    headers = session.calls[0][1]["headers"]
    assert headers["SOAPAction"] == f'"{WSFEX_NS}FEXAuthorize"'
    assert WSFEX_NS in session.calls[0][1]["data"].decode("utf-8")
    assert "<Cbte_Tipo>19</Cbte_Tipo>" in session.calls[0][1]["data"].decode("utf-8")


def test_wsfex_currency_quote_uses_official_fexgetparam_ctz_contract():
    client = WSFEXv1Client(environment="homologacion", session=_Session("<x/>"))
    captured = {}
    client._checked_call = lambda method, arguments=None: captured.update({
        "method": method, "arguments": arguments
    }) or {"FEXResultGet": {"Mon_ctz": "1000.000000"}}
    response = client.available_currency_quote(
        auth={"Token": "t", "Sign": "s", "Cuit": "20123456786"},
        currency_code="USD",
        quote_date=QUOTE_DATE,
    )
    assert captured["method"] == "FEXGetPARAM_Ctz"
    assert captured["arguments"]["Mon_id"] == "USD"
    assert captured["arguments"]["FchCotiz"] == f"{QUOTE_DATE[:4]}-{QUOTE_DATE[4:6]}-{QUOTE_DATE[6:]}"
    assert response["FEXResultGet"]["Mon_ctz"] == "1000.000000"


def test_wsfex_client_recognizes_nested_arca_error_and_invalid_environment():
    nested_error = {"FEXGetPARAM_MONResult": {"FEXErr": {"ErrCode": 1590, "ErrMsg": "Moneda inválida"}}}
    assert WSFEXv1Client._format_remote_error(nested_error) == "Código 1590: Moneda inválida"
    client = WSFEXv1Client(environment="homologacion", session=_Session("<x/>"))
    client.call = lambda method, arguments=None: nested_error
    with pytest.raises(FiscalAuthorizationError, match="Moneda inválida"):
        client._checked_call("FEXGetPARAM_MON")
    with pytest.raises(ValueError, match="Ambiente WSFEXv1"):
        WSFEXv1Client(environment="unknown")


def _company():
    return SimpleNamespace(
        id=44,
        tax_id="20123456786",
        timezone="America/Argentina/Buenos_Aires",
        name="Proveedor de servicios QA",
        address="Domicilio fiscal emisor 123",
        city="Resistencia",
        province="Chaco",
        postal_code="3500",
    )


def _service_sale():
    item = SimpleNamespace(
        quantity=Decimal("2.000000"),
        price=Decimal("50000.00"),
        total_amount=Decimal("100000.00"),
        product=SimpleNamespace(id=81, name="Servicio de desarrollo QA", sku="SVC-81", barcode=None),
    )
    return SimpleNamespace(
        id=8001,
        company_id=44,
        branch_id=3,
        status="confirmada",
        requiere_comprobante=True,
        tipo_comprobante="factura_e",
        date=datetime.now(timezone.utc),
        total_amount=Decimal("100000.00"),
        items=[item],
    )


def _export_data(**overrides):
    value = {
        "confirm_service_export": True,
        "buyer_name": "Cliente exterior QA S.A.",
        "buyer_address": "100 Test Street, Test City",
        "foreign_tax_id": "FOREIGN-TAX-QA",
        "destination_country_code": 840,
        "currency_code": "USD",
        "exchange_rate": "1000.000000",
        "quote_date": QUOTE_DATE,
        "payment_method": "Transferencia bancaria",
        "payment_date": INVOICE_DATE,
        "language_code": 2,
        "unit_code": 7,
    }
    value.update(overrides)
    return value


def test_export_invoice_builder_requires_explicit_service_export_confirmation():
    with pytest.raises(FiscalAuthorizationError, match="Confirmá que esta operación"):
        FiscalExportInvoiceBuilder.build_service_invoice(
            company=_company(),
            sale=_service_sale(),
            config={"fiscal": {"legal_name": "Proveedor QA S.A.", "fiscal_address": "Domicilio fiscal emisor 123", "iva_condition_id": 1}},
            pos_number=9,
            export_data=_export_data(confirm_service_export=False),
        )


def test_export_invoice_builder_converts_pesos_using_explicit_quote_and_preserves_snapshot():
    payload = FiscalExportInvoiceBuilder.build_service_invoice(
        company=_company(),
        sale=_service_sale(),
        config={"fiscal": {"legal_name": "Proveedor QA S.A.", "fiscal_address": "Domicilio fiscal emisor 123", "iva_condition_id": 1}},
        pos_number=9,
        export_data=_export_data(),
    )
    cmp = payload["Cmp"]
    assert cmp["Cbte_Tipo"] == 19
    assert cmp["Tipo_expo"] == 2
    assert cmp["Moneda_Id"] == "USD"
    assert cmp["Moneda_ctz"] == Decimal("1000.000000")
    assert cmp["Imp_total"] == Decimal("100.00")
    assert payload["quote_date"] == QUOTE_DATE
    assert payload["receiver"]["foreign_tax_id"] == "FOREIGN-TAX-QA"
    assert cmp["Items"]["Item"][0]["Pro_total_item"] == Decimal("100.00")
    assert cmp["Items"]["Item"][0]["Pro_qty"] == Decimal("2.000000")


def test_export_invoice_builder_blocks_monotributista_wsfex_flow():
    with pytest.raises(FiscalAuthorizationError, match="monotributistas.*Comprobantes en línea"):
        FiscalExportInvoiceBuilder.build_service_invoice(
            company=_company(),
            sale=_service_sale(),
            config={"fiscal": {
                "legal_name": "Proveedor Monotributista QA",
                "fiscal_address": "Domicilio fiscal emisor 123",
                "iva_condition_id": 6,
            }},
            pos_number=9,
            export_data=_export_data(),
        )


@pytest.mark.parametrize(
    ("sale_changes", "data_changes", "message"),
    [
        ({"tipo_comprobante": "factura_c"}, {}, "Factura E"),
        ({}, {"quote_date": ""}, "fecha de cotización"),
        ({}, {"unit_code": 97}, "unidad ARCA 97"),
        ({}, {"foreign_tax_id": ""}, "número impositivo"),
        ({}, {"payment_date": ""}, "fecha de pago"),
    ],
)
def test_export_invoice_builder_fails_closed_for_incomplete_export_data(sale_changes, data_changes, message):
    sale = _service_sale()
    for key, value in sale_changes.items():
        setattr(sale, key, value)
    with pytest.raises(FiscalAuthorizationError, match=message):
        FiscalExportInvoiceBuilder.build_service_invoice(
            company=_company(),
            sale=sale,
            config={"fiscal": {"legal_name": "Proveedor QA S.A.", "fiscal_address": "Domicilio fiscal emisor 123", "iva_condition_id": 1}},
            pos_number=9,
            export_data=_export_data(**data_changes),
        )


def test_export_parameter_preflight_requires_arca_country_units_language_currency_and_quote():
    class FakeWSFEX:
        def available_countries(self, *, auth):
            return {"FEXResultGet": {"ClsFEXResponse_DST_pais": [
                {"DST_Codigo": "840", "DST_Ds": "País QA"}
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
                {"Mon_Id": "USD", "Mon_Ds": "Dólar estadounidense"}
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

    _validate_export_parameter_catalogs(
        FakeWSFEX(), auth={"Token": "t", "Sign": "s", "Cuit": "20123456786"},
        cmp=_cmp(), payload={"quote_date": QUOTE_DATE},
    )
    with pytest.raises(FiscalAuthorizationError, match="rango"):
        bad = _cmp(Moneda_ctz=Decimal("9000.000000"))
        _validate_export_parameter_catalogs(
            FakeWSFEX(), auth={"Token": "t", "Sign": "s", "Cuit": "20123456786"},
            cmp=bad, payload={"quote_date": QUOTE_DATE},
        )
    with pytest.raises(FiscalAuthorizationError, match="no superar en más de 1"):
        bad = _cmp(Moneda_ctz=Decimal("1002.000000"))
        _validate_export_parameter_catalogs(
            FakeWSFEX(), auth={"Token": "t", "Sign": "s", "Cuit": "20123456786"},
            cmp=bad, payload={"quote_date": QUOTE_DATE},
        )


def test_factura_e_pdf_and_qr_use_the_wsfex_snapshot():
    from datetime import date
    from io import BytesIO

    cmp = _cmp(Fecha_cbte="20261206")
    document = SimpleNamespace(
        status="authorized",
        cae=SYNTHETIC_CAE,
        cae_due_date=date(2026, 12, 15),
        issuer_cuit="20123456786",
        environment="homologacion",
        cbte_tipo=19,
        pos_number=9,
        cbte_number=1,
        currency_code="USD",
        exchange_rate=Decimal("1000.000000"),
        total_amount=Decimal("100.00"),
        receiver_doc_type=None,
        receiver_doc_number=None,
        issued_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
        request_payload_json=__import__("json").dumps({
            "Cmp": cmp,
            "issuer": {"cuit": "20123456786", "legal_name": "Proveedor QA S.A.", "address": "Domicilio fiscal emisor 123"},
            "receiver": {
                "legal_name": "Cliente exterior QA S.A.", "address": "100 Test Street",
                "country_code": 840, "country_name": "País QA", "foreign_tax_id": "FOREIGN-TAX-QA",
            },
            "presentation": {"lines": [{
                "description": "Servicio de desarrollo QA", "quantity": "1",
                "unit_code": 7, "unit_price": "100", "discount": "0", "line_total": "100",
            }]},
        }, default=str),
    )
    qr = build_qr_data(document)
    assert qr["tipoCmp"] == 19
    assert qr["fecha"] == "2026-12-06"
    assert qr["moneda"] == "USD"
    assert qr["tipoCodAut"] == "E"
    pdf = build_fiscal_pdf(company=_company(), document=document, sale=None, billing_config={})
    assert isinstance(pdf, BytesIO)
    assert pdf.getvalue().startswith(b"%PDF")
    assert len(pdf.getvalue()) > 1000
