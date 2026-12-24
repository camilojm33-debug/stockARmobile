from io import BytesIO
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import FileStorage

from services.client_excel_service import (
    ClientImportError,
    build_records,
    create_workbook,
)


def _upload(rows, headers):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clientes"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return FileStorage(stream=buffer, filename="clientes.xlsx")


def test_client_excel_import_parses_full_business_fields():
    upload = _upload(
        [[
            12,
            "Ana Pérez",
            "ana@example.com",
            "3794112233",
            "5493794112233",
            "Av. Siempre Viva 123",
            "Resistencia",
            "Chaco",
            "3500",
            "07/10/1985",
            "1.234,50",
            "5000",
            "Cliente mayorista",
            "Compra mensual",
            "opted_in",
            "No",
            "Sí",
        ]],
        [
            "ID",
            "Nombre",
            "Email",
            "Teléfono",
            "WhatsApp",
            "Dirección",
            "Ciudad",
            "Provincia",
            "Código Postal",
            "Fecha de Nacimiento",
            "Saldo",
            "Límite de Crédito",
            "Notas",
            "Observaciones",
            "Consentimiento Email",
            "Consentimiento WhatsApp",
            "Cuenta Corriente Habilitada",
        ],
    )

    record = build_records(upload)[0]

    assert record["id"] == 12
    assert record["name"] == "Ana Pérez"
    assert record["province"] == "Chaco"
    assert record["postal_code"] == "3500"
    assert str(record["balance"]) == "1234.50"
    assert str(record["credit_limit"]) == "5000"
    assert record["birthday"].isoformat() == "1985-10-07"
    assert record["email_marketing_consent"] == "opted_in"
    assert record["whatsapp_marketing_consent"] == "opted_out"
    assert record["account_current_enabled"] is True


def test_client_excel_import_rejects_duplicate_identity_rows():
    upload = _upload(
        [
            ["Cliente A", "a@example.com"],
            ["Cliente B", "a@example.com"],
        ],
        ["Nombre", "Email"],
    )

    with pytest.raises(ClientImportError, match="duplicado"):
        build_records(upload)


def test_client_excel_import_requires_name():
    upload = _upload(
        [["", "a@example.com"]],
        ["Nombre", "Email"],
    )

    with pytest.raises(ClientImportError, match="nombre es obligatorio"):
        build_records(upload)


def test_client_excel_export_contains_importable_and_derived_columns():
    client = SimpleNamespace(
        id=7,
        name="Cliente Demo",
        email="demo@example.com",
        phone="123",
        whatsapp="456",
        address="Calle 1",
        city="Resistencia",
        province="Chaco",
        postal_code="3500",
        birthday=None,
        balance=100,
        credit_limit=500,
        notes="Notas",
        observations="Obs",
        email_marketing_consent="unknown",
        whatsapp_marketing_consent="opted_in",
        account_current_enabled=True,
        active=True,
    )

    buffer = create_workbook(
        clients=[client],
        client_stats={
            7: {
                "purchase_count": 4,
                "total_spent": 12000.5,
                "quote_count": 2,
                "total_quoted": 18000,
            }
        },
    )

    from openpyxl import load_workbook

    workbook = load_workbook(buffer, read_only=True, data_only=True)
    sheet = workbook["Clientes"]
    headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    row = [cell.value for cell in next(sheet.iter_rows(min_row=2, max_row=2))]

    assert "nombre" in headers
    assert "provincia" in headers
    assert "saldo" in headers
    assert "compras" in headers
    assert "total_comprado" in headers
    assert "presupuestos" in headers
    assert row[headers.index("nombre")] == "Cliente Demo"
    assert row[headers.index("compras")] == 4
    assert row[headers.index("total_comprado")] == 12000.5
    assert "company_id" not in headers
    assert "marketing_unsubscribe_token" not in headers
    workbook.close()


@pytest.mark.parametrize("value", [
    "=1+1", "+1", "-1", "@test", "\t=1+1", "\r=1+1", "\n=1+1",
    " \t\r\n=1+1", " \t+1", " \n-1", " \r@value",
])
def test_client_excel_export_keeps_user_text_literal(value):
    from datetime import date
    from openpyxl import load_workbook

    client = SimpleNamespace(
        id=7, name=value, email=value, phone=value, whatsapp=value,
        address=value, city=value, province=value, postal_code=value,
        fiscal_legal_name=value, fiscal_doc_type=80, fiscal_doc_number=value,
        fiscal_iva_condition_id=1, birthday=date(2000, 1, 2),
        balance=123.5, credit_limit=500, notes=value, observations=value,
        email_marketing_consent=value, whatsapp_marketing_consent=value,
        whatsapp_marketing_consent_evidence=value,
        account_current_enabled=True, active=True,
    )
    workbook = load_workbook(create_workbook(clients=[client], client_stats={}),
                             read_only=True, data_only=False)
    sheet = workbook["Clientes"]
    headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    row = list(next(sheet.iter_rows(min_row=2, max_row=2)))
    for field in (
        "nombre", "email", "telefono", "whatsapp", "direccion", "ciudad",
        "provincia", "codigo_postal", "razon_social_fiscal",
        "numero_documento_fiscal", "notas", "observaciones",
        "consentimiento_email", "consentimiento_whatsapp",
        "evidencia_consentimiento_whatsapp",
    ):
        cell = row[headers.index(field)]
        # XML parsers normalize literal CR and CRLF in the existing XLSX writer.
        assert cell.value == value.replace("\r\n", "\n").replace("\r", "\n")
        assert cell.data_type == "s"
    assert row[headers.index("saldo")].value == 123.5
    assert row[headers.index("saldo")].data_type == "n"
    assert row[headers.index("tipo_documento_fiscal")].data_type == "n"
    assert row[headers.index("fecha_nacimiento")].value == "2000-01-02"
    workbook.close()


def test_client_excel_template_is_exposed_in_client_screen():
    from pathlib import Path

    html = Path("templates/clientes/index.html").read_text(encoding="utf-8")
    assert "Exportar Excel" in html
    assert "Importar Excel" in html
    assert "Descargar plantilla" in html
    assert 'enctype="multipart/form-data"' in html


def test_client_excel_import_and_export_include_fiscal_identity_fields():
    upload = _upload(
        [[
            "Comercial SRL",
            "Comercial SRL",
            80,
            "20123456786",
            1,
        ]],
        [
            "Nombre",
            "Razón Social Fiscal",
            "Tipo Documento Fiscal",
            "Número Documento Fiscal",
            "Condición IVA Receptor ID",
        ],
    )
    record = build_records(upload)[0]
    assert record["fiscal_legal_name"] == "Comercial SRL"
    assert record["fiscal_doc_type"] == 80
    assert record["fiscal_doc_number"] == "20123456786"
    assert record["fiscal_iva_condition_id"] == 1

    client = SimpleNamespace(
        id=21,
        name="Comercial SRL",
        email=None,
        phone=None,
        whatsapp=None,
        address=None,
        city=None,
        province=None,
        postal_code=None,
        fiscal_legal_name="Comercial SRL",
        fiscal_doc_type=80,
        fiscal_doc_number="20123456786",
        fiscal_iva_condition_id=1,
        birthday=None,
        balance=0,
        credit_limit=0,
        notes=None,
        observations=None,
        email_marketing_consent="unknown",
        whatsapp_marketing_consent="unknown",
        account_current_enabled=False,
        active=True,
    )
    buffer = create_workbook(clients=[client], client_stats={})
    from openpyxl import load_workbook
    workbook = load_workbook(buffer, read_only=True, data_only=True)
    sheet = workbook["Clientes"]
    headers = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    row = [cell.value for cell in next(sheet.iter_rows(min_row=2, max_row=2))]
    assert row[headers.index("razon_social_fiscal")] == "Comercial SRL"
    assert row[headers.index("tipo_documento_fiscal")] == 80
    assert str(row[headers.index("numero_documento_fiscal")]) == "20123456786"
    assert row[headers.index("condicion_iva_receptor_id")] == 1
    workbook.close()
