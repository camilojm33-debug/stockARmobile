from datetime import date
from types import SimpleNamespace

from services.sales.receipt_service import ReceiptService


def _document(**overrides):
    values = {
        "status": "authorized",
        "cae": "71234567890123",
        "cae_due_date": date(2027, 1, 15),
        "environment": "produccion",
        "cbte_tipo": 6,
        "pos_number": 4,
        "cbte_number": 125,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_authorized_fiscal_lines_include_cae_number_due_date_and_environment():
    lines = ReceiptService.fiscal_lines(_document())

    assert "COMPROBANTE FISCAL ARCA" in lines
    assert "FACTURA B 00004-00000125" in lines
    assert "CAE: 71234567890123" in lines
    assert "Vencimiento CAE: 15/01/2027" in lines
    assert "Ambiente: PRODUCCION" in lines


def test_homologation_ticket_is_explicitly_marked_as_test_document():
    lines = ReceiptService.fiscal_lines(_document(environment="homologacion"))

    assert "Ambiente: DOCUMENTO DE PRUEBA - HOMOLOGACION" in lines


def test_ticket_never_displays_a_cae_for_pending_or_rejected_documents():
    assert ReceiptService.fiscal_lines(_document(status="pending")) == []
    assert ReceiptService.fiscal_lines(_document(status="rejected")) == []


def test_ticket_never_displays_a_cae_without_a_valid_fiscal_environment():
    assert ReceiptService.fiscal_lines(_document(environment="")) == []
    assert ReceiptService.fiscal_lines(_document(cae="")) == []
