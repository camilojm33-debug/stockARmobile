from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import xml.etree.ElementTree as ET

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from services.fiscal.certificates import inspect_certificate
from services.fiscal.credential_vault import decrypt_secret, encrypt_secret
from services.fiscal.exceptions import (
    FiscalConfigurationError,
    FiscalCredentialError,
    FiscalAuthorizationError,
    FiscalTransportError,
)
from services.fiscal.wsaa_client import WSAAClient, build_tra, sign_tra_cms
from services.fiscal.wsfev1_client import WSFEv1Client, validate_invoice_request
from services.fiscal.qr_service import build_qr_data, build_qr_url, create_qr_png


@pytest.mark.parametrize("response", [{}, {"Errors": {"Err": {"Code": 1}}}, {"ResultGet": ""}])
def test_points_query_does_not_report_success_for_incomplete_or_error_response(monkeypatch, response):
    client = WSFEv1Client(environment="homologacion")
    monkeypatch.setattr(client, "call", lambda *args, **kwargs: response)
    with pytest.raises(FiscalAuthorizationError, match="no confirmó"):
        client.available_points(auth={})


def test_points_query_exposes_sanitized_arca_error_code_and_message(monkeypatch):
    client = WSFEv1Client(environment="homologacion")
    response = {
        "Errors": {
            "Err": {
                "Code": "600",
                "Msg": "El CUIT no se encuentra autorizado para utilizar este servicio."
            }
        }
    }
    monkeypatch.setattr(client, "call", lambda *args, **kwargs: response)

    with pytest.raises(FiscalAuthorizationError) as error:
        client.available_points(auth={})

    assert "Código 600" in str(error.value)
    assert "no se encuentra autorizado" in str(error.value)


def test_authenticated_invoice_types_query_confirms_wsfev1_response(monkeypatch):
    client = WSFEv1Client(environment="homologacion")
    expected = {"ResultGet": {"CbteTipo": [{"Id": "6", "Desc": "Factura B"}]}}
    calls = []

    def fake_call(method, *, arguments=None):
        calls.append((method, arguments))
        return expected

    monkeypatch.setattr(client, "call", fake_call)
    assert client.available_invoice_types(auth={"Token": "t", "Sign": "s", "Cuit": 20365069043}) == expected
    assert calls[0][0] == "FEParamGetTiposCbte"
    assert calls[0][1]["Auth"]["Cuit"] == 20365069043


@pytest.mark.parametrize(
    "response",
    [{}, {"Errors": {"Err": {"Code": 600, "Msg": "No autorizado"}}}, {"ResultGet": ""}],
)
def test_authenticated_invoice_types_query_fails_closed(monkeypatch, response):
    client = WSFEv1Client(environment="homologacion")
    monkeypatch.setattr(client, "call", lambda *args, **kwargs: response)
    with pytest.raises(FiscalAuthorizationError, match="WSFEv1 no confirmó"):
        client.available_invoice_types(auth={})


def test_empty_points_code_602_is_classified_only_for_pos_method():
    assert WSFEv1Client.is_empty_points_result_error(
        "ARCA no confirmó la consulta de puntos de venta. Diagnóstico de ARCA: Código 602: Sin Resultados: - Metodo FEParamGetPtosVenta."
    )
    assert not WSFEv1Client.is_empty_points_result_error("Código 600: Usuario no autorizado.")


def _certificate_pair(cuit="20-12345678-6", *, valid_days=30):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "StockArMobile test certificate"),
        x509.NameAttribute(NameOID.SERIAL_NUMBER, f"CUIT {cuit}"),
    ])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic test CA")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=valid_days))
        .sign(issuer_key, hashes.SHA256())
    )
    return (
        certificate.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def test_credential_vault_encrypts_and_decrypts_with_explicit_version(monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")
    encrypted, version = encrypt_secret("sensitive-ticket")
    assert version == "v1"
    assert encrypted != b"sensitive-ticket"
    assert decrypt_secret(encrypted, version) == b"sensitive-ticket"


def test_credential_vault_fails_closed_without_master_key(monkeypatch):
    monkeypatch.delenv("ARCA_CREDENTIALS_MASTER_KEY", raising=False)
    monkeypatch.setenv("ARCA_CREDENTIALS_KEY_VERSION", "v1")
    with pytest.raises(FiscalConfigurationError):
        encrypt_secret("private-material")


def test_credential_vault_rejects_wrong_key(monkeypatch):
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    encrypted, version = encrypt_secret("ticket")
    monkeypatch.setenv("ARCA_CREDENTIALS_MASTER_KEY", Fernet.generate_key().decode("ascii"))
    with pytest.raises(FiscalCredentialError):
        decrypt_secret(encrypted, version)


def test_normalize_cuit_accepts_valid_check_digit_and_rejects_invalid_one():
    from services.fiscal.certificates import normalize_cuit

    assert normalize_cuit("20-12345678-6") == "20123456786"
    with pytest.raises(FiscalCredentialError, match="dígito verificador"):
        normalize_cuit("20-12345678-9")


def test_certificate_inspection_checks_pair_and_tenant_cuit():
    cert_pem, key_pem = _certificate_pair()
    result = inspect_certificate(cert_pem, key_pem, expected_cuit="20123456786")
    assert result["cuit"] == "20123456786"
    assert len(result["fingerprint"]) == 64
    assert result["not_after"] > result["not_before"]


def test_certificate_inspection_rejects_mismatched_cuit():
    cert_pem, key_pem = _certificate_pair()
    with pytest.raises(FiscalCredentialError, match="CUIT titular"):
        inspect_certificate(cert_pem, key_pem, expected_cuit="30765432109")


def test_certificate_inspection_rejects_mismatched_private_key():
    cert_pem, _key_pem = _certificate_pair()
    _other_cert, other_key = _certificate_pair()
    with pytest.raises(FiscalCredentialError, match="no corresponden"):
        inspect_certificate(cert_pem, other_key, expected_cuit="20123456786")


def test_certificate_inspection_rejects_self_signed_and_non_rsa():
    from cryptography.hazmat.primitives.asymmetric import ec

    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.SERIAL_NUMBER, "CUIT 20-12345678-6")])
    for key in (rsa.generate_private_key(public_exponent=65537, key_size=2048), ec.generate_private_key(ec.SECP256R1())):
        certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
        private_key = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        with pytest.raises(FiscalCredentialError):
            inspect_certificate(certificate.public_bytes(serialization.Encoding.PEM), private_key, expected_cuit="20123456786")


def test_wsaa_tra_has_expected_service_and_validity_window():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    root = ET.fromstring(build_tra("wsfe", now=now))
    assert root.tag == "loginTicketRequest"
    assert root.findtext("./service") == "wsfe"
    generated = datetime.fromisoformat(root.findtext("./header/generationTime"))
    expires = datetime.fromisoformat(root.findtext("./header/expirationTime"))
    assert generated == now - timedelta(minutes=5)
    assert expires == now + timedelta(minutes=10)


def test_wsaa_cms_contains_signing_certificate():
    cert_pem, key_pem = _certificate_pair()
    cms = sign_tra_cms(build_tra("wsfe"), cert_pem, key_pem)
    expected = x509.load_pem_x509_certificate(cert_pem)
    embedded = pkcs7.load_der_pkcs7_certificates(cms)
    assert len(embedded) == 1
    assert embedded[0].fingerprint(hashes.SHA256()) == expected.fingerprint(hashes.SHA256())

    # ARCA requires an attached CMS SignedData using SHA1+RSA. Verify both
    # the signature and the embedded TRA with OpenSSL (without trusting the
    # test self-signed certificate as a CA).
    import shutil
    import subprocess
    import tempfile
    openssl = shutil.which("openssl")
    assert openssl, "OpenSSL CLI must be installed in the runtime image."
    tra = build_tra("wsfe", now=datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc))
    cms = sign_tra_cms(tra, cert_pem, key_pem)
    with tempfile.TemporaryDirectory(prefix="stockarmobile-wsaa-test-") as directory:
        cms_path = f"{directory}/request.cms"
        output_path = f"{directory}/verified-tra.xml"
        with open(cms_path, "wb") as stream:
            stream.write(cms)
        result = subprocess.run(
            [openssl, "cms", "-verify", "-inform", "DER", "-in", cms_path,
             "-noverify", "-binary", "-out", output_path],
            check=False, capture_output=True, timeout=20, shell=False,
        )
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        with open(output_path, "rb") as stream:
            assert stream.read() == tra

        metadata = subprocess.run(
            [openssl, "cms", "-cmsout", "-print", "-inform", "DER", "-in", cms_path],
            check=False, capture_output=True, text=True, timeout=20, shell=False,
        )
        assert metadata.returncode == 0
        assert "sha1" in metadata.stdout.lower()


def test_wsaa_login_uses_official_empty_soap_action_and_returns_ticket():
    import base64

    cert_pem, key_pem = _certificate_pair()
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
    ticket_xml = (
        "<loginTicketResponse><header><expirationTime>"
        + expires
        + "</expirationTime></header><credentials><token>token-value</token>"
        "<sign>sign-value</sign></credentials></loginTicketResponse>"
    )
    soap_response = (
        '<?xml version="1.0"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body><loginCmsResponse xmlns="http://wsaa.view.sua.dvadac.desein.afip.gov">'
        "<loginCmsReturn><![CDATA["
        + ticket_xml
        + "]]></loginCmsReturn></loginCmsResponse></soap:Body></soap:Envelope>"
    ).encode("utf-8")
    session = _FakeSession(_FakeResponse(soap_response))
    result = WSAAClient(session=session).login(
        certificate_pem=cert_pem,
        private_key_pem=key_pem,
        environment="homologacion",
        service="wsfe",
    )

    assert result["token"] == "token-value"
    assert result["sign"] == "sign-value"
    assert result["expires_at"] > datetime.now(timezone.utc).replace(tzinfo=None)
    url, request_kwargs = session.calls[0]
    assert url == "https://wsaahomo.afip.gov.ar/ws/services/LoginCms"
    assert request_kwargs["headers"]["SOAPAction"] == '""'
    request_xml = ET.fromstring(request_kwargs["data"])
    cms_b64 = request_xml.findtext(".//{http://wsaa.view.sua.dvadac.desein.afip.gov}in0")
    assert cms_b64
    assert pkcs7.load_der_pkcs7_certificates(base64.b64decode(cms_b64))


def test_wsaa_tra_uses_the_official_wsfex_service_name():
    request_xml = ET.fromstring(build_tra("wsfex"))
    assert request_xml.findtext("service") == "wsfex"


def test_wsaa_login_surfaces_wsfex_soap_fault_even_when_http_status_is_500(monkeypatch):
    from types import SimpleNamespace

    from services.fiscal import wsaa_client

    monkeypatch.setattr(wsaa_client, "sign_tra_cms", lambda *_args: b"synthetic-cms")
    fault = (
        b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        b"<soap:Body><soap:Fault><faultcode>soap:Server</faultcode>"
        b"<faultstring>Computador no autorizado para acceder al servicio</faultstring>"
        b"</soap:Fault></soap:Body></soap:Envelope>"
    )

    class Session:
        def post(self, _url, **_kwargs):
            return SimpleNamespace(status_code=500, content=fault)

    with pytest.raises(FiscalAuthorizationError) as error:
        WSAAClient(session=Session()).login(
            certificate_pem=b"certificate",
            private_key_pem=b"private-key",
            environment="homologacion",
            service="wsfex",
        )

    message = str(error.value)
    assert "Computador no autorizado" in message
    assert "wsfex" in message
    assert "Factura Electrónica de exportación" in message


def test_wsaa_login_reports_http_status_when_gateway_returns_non_soap_error(monkeypatch):
    from types import SimpleNamespace

    from services.fiscal import wsaa_client

    monkeypatch.setattr(wsaa_client, "sign_tra_cms", lambda *_args: b"synthetic-cms")

    class Session:
        def post(self, _url, **_kwargs):
            return SimpleNamespace(status_code=503, content=b"upstream unavailable")

    with pytest.raises(FiscalTransportError, match="HTTP 503"):
        WSAAClient(session=Session()).login(
            certificate_pem=b"certificate",
            private_key_pem=b"private-key",
            environment="homologacion",
            service="wsfex",
        )


def test_wsaa_login_reports_timeout_separately_from_authorization_failure(monkeypatch):
    import requests

    from services.fiscal import wsaa_client

    monkeypatch.setattr(wsaa_client, "sign_tra_cms", lambda *_args: b"synthetic-cms")

    class Session:
        def post(self, _url, **_kwargs):
            raise requests.Timeout("synthetic timeout")

    with pytest.raises(FiscalTransportError, match="tiempo de espera.*wsfex.*homologacion"):
        WSAAClient(session=Session()).login(
            certificate_pem=b"certificate",
            private_key_pem=b"private-key",
            environment="homologacion",
            service="wsfex",
        )


def _valid_invoice_payload():
    return {
        "FeCabReq": {"CantReg": 1, "PtoVta": 3, "CbteTipo": 6},
        "FeDetReq": {
            "FECAEDetRequest": [{
                "Concepto": 1,
                "DocTipo": 99,
                "DocNro": 0,
                "CbteDesde": 1,
                "CbteHasta": 1,
                "CbteFch": "20261130",
                "ImpTotal": "121.00",
                "ImpTotConc": "0.00",
                "ImpNeto": "100.00",
                "ImpOpEx": "0.00",
                "ImpIVA": "21.00",
                "ImpTrib": "0.00",
                "MonId": "PES",
                "MonCotiz": "1",
                "CondicionIVAReceptorId": 5,
                "Iva": {"AlicIva": [{"Id": 5, "BaseImp": "100.00", "Importe": "21.00"}]},
            }]
        },
    }


def test_wsfe_invoice_validation_accepts_complete_single_invoice():
    payload = validate_invoice_request(_valid_invoice_payload())
    assert payload["FeCabReq"]["CantReg"] == 1
    assert payload["FeDetReq"]["FECAEDetRequest"][0]["CondicionIVAReceptorId"] == 5


def test_wsfe_invoice_validation_requires_receiver_iva_condition():
    payload = _valid_invoice_payload()
    del payload["FeDetReq"]["FECAEDetRequest"][0]["CondicionIVAReceptorId"]
    with pytest.raises(FiscalAuthorizationError, match="CondicionIVAReceptorId"):
        validate_invoice_request(payload)


def test_wsfe_invoice_validation_rejects_missing_iva_breakdown():
    payload = _valid_invoice_payload()
    payload["FeDetReq"]["FECAEDetRequest"][0]["Iva"] = {}
    with pytest.raises(FiscalAuthorizationError, match="falta el detalle Iva"):
        validate_invoice_request(payload)


def test_wsfe_invoice_validation_rejects_iva_sum_mismatch():
    payload = _valid_invoice_payload()
    payload["FeDetReq"]["FECAEDetRequest"][0]["Iva"]["AlicIva"][0]["Importe"] = "20.00"
    with pytest.raises(FiscalAuthorizationError, match="no coincide con ImpIVA"):
        validate_invoice_request(payload)


def test_wsfe_invoice_validation_requires_tribute_detail_when_amount_is_positive():
    payload = _valid_invoice_payload()
    row = payload["FeDetReq"]["FECAEDetRequest"][0]
    row["ImpTotal"] = "123.00"
    row["ImpTrib"] = "2.00"
    with pytest.raises(FiscalAuthorizationError, match="falta el detalle Tributos"):
        validate_invoice_request(payload)



def test_wsfe_invoice_validation_rejects_non_finite_amounts():
    payload = _valid_invoice_payload()
    payload["FeDetReq"]["FECAEDetRequest"][0]["ImpTotal"] = "NaN"
    with pytest.raises(FiscalAuthorizationError, match="finitos"):
        validate_invoice_request(payload)


def test_qr_contains_official_version_one_fields_for_authorized_cae_document():
    from types import SimpleNamespace

    document = SimpleNamespace(
        status="authorized",
        cae="70417054367476",
        issuer_cuit="30-00000000-7",
        pos_number=10,
        cbte_tipo=1,
        cbte_number=94,
        total_amount=Decimal("12100.00"),
        currency_code="PES",
        exchange_rate=Decimal("1.000000"),
        receiver_doc_type=80,
        receiver_doc_number="20000000001",
        request_payload_json='{"FeDetReq":{"FECAEDetRequest":[{"CbteFch":"20261130"}]}}',
        issued_at=datetime(2026, 11, 30),
    )
    data = build_qr_data(document)
    assert data == {
        "ver": 1,
        "fecha": "2026-11-30",
        "cuit": 30000000007,
        "ptoVta": 10,
        "tipoCmp": 1,
        "nroCmp": 94,
        "importe": 12100.0,
        "moneda": "PES",
        "ctz": 1.0,
        "tipoCodAut": "E",
        "codAut": 70417054367476,
        "tipoDocRec": 80,
        "nroDocRec": 20000000001,
    }
    url = build_qr_url(document)
    from urllib.parse import parse_qs, urlsplit
    import base64
    encoded = parse_qs(urlsplit(url).query)["p"][0]
    assert json.loads(base64.b64decode(encoded).decode("utf-8")) == data
    image = create_qr_png(document)
    assert image.read(8) == b"\x89PNG\r\n\x1a\n"


def test_qr_refuses_non_authorized_document():
    from types import SimpleNamespace
    document = SimpleNamespace(status="pending")
    with pytest.raises(FiscalAuthorizationError, match="Solo se puede generar QR"):
        build_qr_data(document)

def test_wsfe_invoice_validation_rejects_total_mismatch():
    payload = _valid_invoice_payload()
    payload["FeDetReq"]["FECAEDetRequest"][0]["ImpTotal"] = "120.00"
    with pytest.raises(FiscalAuthorizationError, match="total no coincide"):
        validate_invoice_request(payload)


def test_wsfe_invoice_validation_rejects_multiple_documents_per_request():
    payload = _valid_invoice_payload()
    payload["FeCabReq"]["CantReg"] = 2
    payload["FeDetReq"]["FECAEDetRequest"].append(dict(payload["FeDetReq"]["FECAEDetRequest"][0]))
    with pytest.raises(FiscalAuthorizationError, match="exactamente un comprobante"):
        validate_invoice_request(payload)


def test_wsfe_invoice_validation_does_not_discard_unknown_fields():
    payload = _valid_invoice_payload()
    payload["FeDetReq"]["FECAEDetRequest"][0]["Iva"]["unexpected"] = "synthetic"
    with pytest.raises(FiscalAuthorizationError, match="campos no admitidos"):
        validate_invoice_request(payload)


class _FakeResponse:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        return None


class _FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


@pytest.mark.parametrize("document_type", [1, 6, 11])
def test_wsfe_authorization_xml_obeys_official_amount_order(document_type):
    from copy import deepcopy
    from pathlib import Path
    import xmlschema

    payload = _valid_invoice_payload()
    payload["FeCabReq"]["CbteTipo"] = document_type
    if document_type == 11:
        row = payload["FeDetReq"]["FECAEDetRequest"][0]
        row["ImpNeto"] = row["ImpTotal"]
        row["ImpIVA"] = "0"
        row.pop("Iva")
    elif document_type == 6:
        row = payload["FeDetReq"]["FECAEDetRequest"][0]
        row.update({"ImpNeto": "200", "ImpIVA": "31.50", "ImpTrib": "3", "ImpTotal": "234.50"})
        row["Iva"] = {"AlicIva": [{"Importe": "21", "BaseImp": "100", "Id": 5}, {"Importe": "10.50", "BaseImp": "100", "Id": 4}]}
        row["Tributos"] = {"Tributo": [{"Importe": "3", "Alic": "3", "BaseImp": "100", "Desc": "Tributo sintetico", "Id": 99}]}
    session = _FakeSession(_FakeResponse(b"<Envelope><FECAESolicitarResult /></Envelope>"))
    client = WSFEv1Client(environment="homologacion", session=session)
    client.request_cae(auth={"Token": "synthetic", "Sign": "synthetic", "Cuit": "20123456786"}, payload=payload)
    root = ET.fromstring(session.calls[0][1]["data"])
    detail = root.find(".//{http://ar.gov.afip.dif.FEV1/}FECAEDetRequest")
    fields = [child.tag.rsplit("}", 1)[-1] for child in detail]
    assert fields.index("ImpTrib") < fields.index("ImpIVA")
    wsdl = ET.parse(Path(__file__).with_name("wsfev1_homologacion.wsdl"))
    source = next(node for node in wsdl.iter() if node.tag == "{http://www.w3.org/2001/XMLSchema}schema")
    source.set("xmlns:s", "http://www.w3.org/2001/XMLSchema")
    source.set("xmlns:tns", "http://ar.gov.afip.dif.FEV1/")
    schema = xmlschema.XMLSchema(ET.tostring(source, encoding="unicode"))
    envelope = ET.fromstring(session.calls[0][1]["data"])
    operation = envelope.find(".//{http://ar.gov.afip.dif.FEV1/}FECAESolicitar")
    schema.validate(operation)

    invalid = deepcopy(operation)
    invalid_detail = invalid.find(".//{http://ar.gov.afip.dif.FEV1/}FECAEDetRequest")
    tribute = invalid_detail.find("{http://ar.gov.afip.dif.FEV1/}ImpTrib")
    invalid_detail.remove(tribute)
    invalid_detail.append(tribute)
    with pytest.raises(xmlschema.XMLSchemaValidationError):
        schema.validate(invalid)


def test_wsfe_last_authorized_builds_auth_with_issuer_cuit_and_parses_response():
    xml = b"""<?xml version="1.0"?>
    <soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
      <soap:Body><FECompUltimoAutorizadoResponse xmlns="http://ar.gov.afip.dif.FEV1/">
        <FECompUltimoAutorizadoResult><PtoVta>3</PtoVta><CbteTipo>6</CbteTipo><CbteNro>42</CbteNro></FECompUltimoAutorizadoResult>
      </FECompUltimoAutorizadoResponse></soap:Body></soap:Envelope>"""
    session = _FakeSession(_FakeResponse(xml))
    client = WSFEv1Client(environment="homologacion", session=session)
    result = client.last_authorized(
        auth={"Token": "token-value", "Sign": "sign-value", "Cuit": "20123456786"},
        pos_number=3,
        cbte_tipo=6,
    )
    assert result["CbteNro"] == "42"
    body = session.calls[0][1]["data"]
    soap_root = ET.fromstring(body)
    operation = soap_root.find(f".//{{http://ar.gov.afip.dif.FEV1/}}FECompUltimoAutorizado")
    assert operation is not None
    auth = operation.find("{http://ar.gov.afip.dif.FEV1/}Auth")
    assert auth.findtext("{http://ar.gov.afip.dif.FEV1/}Cuit") == "20123456786"
    assert operation.findtext("{http://ar.gov.afip.dif.FEV1/}PtoVta") == "3"
    assert "https://wswhomo.afip.gov.ar/wsfev1/service.asmx" in session.calls[0][0]


def test_wsfe_consulta_uses_correct_request_element():
    xml = b"""<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
    <soap:Body><FECompConsultarResponse xmlns="http://ar.gov.afip.dif.FEV1/">
    <FECompConsultarResult><ResultGet><Resultado>A</Resultado><CodAutorizacion>12345678901234</CodAutorizacion></ResultGet></FECompConsultarResult>
    </FECompConsultarResponse></soap:Body></soap:Envelope>"""
    session = _FakeSession(_FakeResponse(xml))
    client = WSFEv1Client(environment="homologacion", session=session)
    result = client.consult_document(
        auth={"Token": "t", "Sign": "s", "Cuit": "20123456786"},
        pos_number=3,
        cbte_tipo=6,
        cbte_number=42,
    )
    assert result["ResultGet"]["Resultado"] == "A"
    soap_root = ET.fromstring(session.calls[0][1]["data"])
    operation = soap_root.find(".//{http://ar.gov.afip.dif.FEV1/}FECompConsultar")
    assert operation is not None
    request_node = operation.find("{http://ar.gov.afip.dif.FEV1/}FeCompConsReq")
    assert request_node is not None
    assert request_node.findtext("{http://ar.gov.afip.dif.FEV1/}CbteNro") == "42"


def test_last_authorized_queries_requested_pos_and_receipt_type(monkeypatch):
    client = WSFEv1Client(environment="homologacion")
    expected = {"PtoVta": 3, "CbteTipo": 11, "CbteNro": 0}
    calls = []

    def fake_call(method, *, arguments=None):
        calls.append((method, arguments))
        return expected

    monkeypatch.setattr(client, "call", fake_call)
    result = client.last_authorized(
        auth={"Token": "token-test", "Sign": "sign-test", "Cuit": 20365069043},
        pos_number=3,
        cbte_tipo=11,
    )

    assert result == expected
    assert calls == [(
        "FECompUltimoAutorizado",
        {"Auth": {"Token": "token-test", "Sign": "sign-test", "Cuit": 20365069043}, "PtoVta": 3, "CbteTipo": 11},
    )]
