import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.fiscal.exceptions import FiscalAuthorizationError, FiscalConfigurationError
from services.fiscal.invoice_builder import FiscalInvoiceBuilder


def _sale(*, doc_type="factura_a", receiver=None, items=None, tax="21.00", total="121.00"):
    receiver = receiver or {
        "legal_name": "Cliente Responsable Inscripto",
        "doc_type": 80,
        "doc_number": "20123456786",
        "iva_condition_id": 1,
        "address": "Calle 123",
    }
    items = items or [
        SimpleNamespace(
            fiscal_iva_treatment_snapshot="gravado",
            fiscal_iva_rate_id_snapshot=5,
            fiscal_price_includes_iva_snapshot=False,
            total_amount=Decimal("100.00"),
            price=Decimal("100.00"),
            quantity=1,
            discount=Decimal("0.00"),
            product=SimpleNamespace(name="Producto A"),
        )
    ]
    return SimpleNamespace(
        id=17,
        company_id=4,
        branch_id=2,
        status="confirmada",
        requiere_comprobante=True,
        tipo_comprobante=doc_type,
        fiscal_snapshot_captured_at=datetime(2026, 11, 30, 12, 0),
        fiscal_receiver_snapshot_json=json.dumps(receiver),
        date=datetime.now(timezone.utc),
        tax=Decimal(tax),
        total_amount=Decimal(total),
        items=items,
    )


def _company(condition=1):
    return SimpleNamespace(id=4, tax_id="30-12345678-1")


def _config(condition=1):
    return {"fiscal": {"iva_condition_id": condition}}


def test_build_factura_a_uses_recipient_and_issuer_cuits_and_discriminates_iva():
    payload = FiscalInvoiceBuilder.build(
        company=_company(), sale=_sale(), config=_config(), pos_number=7
    )
    row = payload["FeDetReq"]["FECAEDetRequest"][0]
    assert payload["FeCabReq"] == {"CantReg": 1, "PtoVta": 7, "CbteTipo": 1}
    assert row["DocTipo"] == 80
    assert row["DocNro"] == 20123456786
    assert row["CondicionIVAReceptorId"] == 1
    assert row["ImpNeto"] == Decimal("100.00")
    assert row["ImpIVA"] == Decimal("21.00")
    assert row["ImpTotal"] == Decimal("121.00")
    assert row["Iva"]["AlicIva"] == [{"Id": 5, "BaseImp": Decimal("100.00"), "Importe": Decimal("21.00")}]


def test_build_factura_b_with_included_iva_extracts_tax_from_gross_price():
    receiver = {
        "legal_name": "Consumidor final",
        "doc_type": 99,
        "doc_number": "0",
        "iva_condition_id": 5,
    }
    item = SimpleNamespace(
        fiscal_iva_treatment_snapshot="gravado",
        fiscal_iva_rate_id_snapshot=5,
        fiscal_price_includes_iva_snapshot=True,
        total_amount=Decimal("121.00"),
        price=Decimal("121.00"),
        quantity=1,
        discount=Decimal("0.00"),
        product=SimpleNamespace(name="Producto incluido"),
    )
    sale = _sale(doc_type="factura_b", receiver=receiver, items=[item], tax="0", total="121")
    payload = FiscalInvoiceBuilder.build(
        company=_company(), sale=sale, config=_config(1), pos_number=7
    )
    row = payload["FeDetReq"]["FECAEDetRequest"][0]
    assert payload["FeCabReq"]["CbteTipo"] == 6
    assert row["DocTipo"] == 99 and row["DocNro"] == 0
    assert row["ImpNeto"] == Decimal("100.00")
    assert row["ImpIVA"] == Decimal("21.00")
    assert row["ImpTotal"] == Decimal("121.00")


def test_build_includes_exempt_and_non_taxed_totals_separately():
    items = [
        SimpleNamespace(fiscal_iva_treatment_snapshot="exento", fiscal_iva_rate_id_snapshot=None, fiscal_price_includes_iva_snapshot=None, total_amount=Decimal("50"), price=50, quantity=1, discount=0, product=None),
        SimpleNamespace(fiscal_iva_treatment_snapshot="no_gravado", fiscal_iva_rate_id_snapshot=None, fiscal_price_includes_iva_snapshot=None, total_amount=Decimal("25"), price=25, quantity=1, discount=0, product=None),
        SimpleNamespace(fiscal_iva_treatment_snapshot="gravado", fiscal_iva_rate_id_snapshot=5, fiscal_price_includes_iva_snapshot=False, total_amount=Decimal("200"), price=200, quantity=1, discount=0, product=None),
    ]
    sale = _sale(items=items, tax="42", total="317")
    payload = FiscalInvoiceBuilder.build(company=_company(), sale=sale, config=_config(), pos_number=7)
    row = payload["FeDetReq"]["FECAEDetRequest"][0]
    assert row["ImpOpEx"] == Decimal("50.00")
    assert row["ImpTotConc"] == Decimal("25.00")
    assert row["ImpNeto"] == Decimal("200.00")
    assert row["ImpIVA"] == Decimal("42.00")
    assert row["ImpTotal"] == Decimal("317.00")


def test_build_factura_c_does_not_discriminate_iva():
    item = SimpleNamespace(
        fiscal_iva_treatment_snapshot="gravado",
        fiscal_iva_rate_id_snapshot=None,
        fiscal_price_includes_iva_snapshot=None,
        total_amount=Decimal("121.00"),
        price=Decimal("121.00"),
        quantity=1,
        discount=Decimal("0.00"),
        product=None,
    )
    sale = _sale(doc_type="factura_c", items=[item], tax="0", total="121")
    payload = FiscalInvoiceBuilder.build(
        company=_company(), sale=sale, config=_config(6), pos_number=7
    )
    row = payload["FeDetReq"]["FECAEDetRequest"][0]
    assert payload["FeCabReq"]["CbteTipo"] == 11
    assert row["ImpNeto"] == Decimal("121.00")
    assert row["ImpIVA"] == Decimal("0.00")
    assert row["ImpOpEx"] == Decimal("0.00")
    assert row["ImpTotConc"] == Decimal("0.00")
    assert "Iva" not in row


def test_build_rejects_historical_sales_without_immutable_snapshot():
    sale = _sale()
    sale.fiscal_receiver_snapshot_json = None
    with pytest.raises(FiscalAuthorizationError, match="fotografía fiscal"):
        FiscalInvoiceBuilder.build(company=_company(), sale=sale, config=_config(), pos_number=7)


def test_build_rejects_unconfigured_product_iva_treatment():
    item = _sale().items[0]
    item.fiscal_iva_treatment_snapshot = None
    with pytest.raises(FiscalAuthorizationError, match="no tenía tratamiento fiscal"):
        FiscalInvoiceBuilder.build(company=_company(), sale=_sale(items=[item]), config=_config(), pos_number=7)


def test_build_rejects_sale_tax_different_from_explicit_product_vat():
    sale = _sale(tax="5", total="105")
    with pytest.raises(FiscalAuthorizationError, match="IVA registrado"):
        FiscalInvoiceBuilder.build(company=_company(), sale=sale, config=_config(), pos_number=7)


def test_build_rejects_factura_a_without_receiver_cuit():
    receiver = {
        "legal_name": "Consumidor final",
        "doc_type": 99,
        "doc_number": "0",
        "iva_condition_id": 5,
    }
    with pytest.raises(FiscalAuthorizationError, match="Factura A requiere"):
        FiscalInvoiceBuilder.build(
            company=_company(),
            sale=_sale(receiver=receiver),
            config=_config(),
            pos_number=7,
        )


@pytest.mark.parametrize("invalid_cuit", ["20123456780", "20X123456786", "2012345678"])
def test_build_rejects_invalid_receiver_cuit(invalid_cuit):
    receiver = {"legal_name": "Cliente", "doc_type": 80, "doc_number": invalid_cuit, "iva_condition_id": 1}
    with pytest.raises(FiscalAuthorizationError, match="CUIT del receptor"):
        FiscalInvoiceBuilder.build(company=_company(), sale=_sale(receiver=receiver), config=_config(), pos_number=7)


def test_build_rejects_factura_c_for_responsable_inscripto_emitter():
    sale = _sale(doc_type="factura_c", tax="0", total="100")
    with pytest.raises(FiscalAuthorizationError, match="Responsable Inscripto"):
        FiscalInvoiceBuilder.build(company=_company(), sale=sale, config=_config(1), pos_number=7)


def test_build_requires_explicit_issuer_iva_condition():
    with pytest.raises(FiscalConfigurationError, match="condición frente al IVA del emisor"):
        FiscalInvoiceBuilder.build(company=_company(), sale=_sale(), config=_config(None), pos_number=7)


@pytest.mark.parametrize("doc_type", ["factura_a", "factura_b"])
def test_build_rejects_factura_a_and_b_for_monotributista_emitter(doc_type):
    sale = _sale(doc_type=doc_type)
    with pytest.raises(FiscalAuthorizationError, match="condición fiscal del emisor requiere Factura C"):
        FiscalInvoiceBuilder.build(
            company=_company(),
            sale=sale,
            config=_config(6),
            pos_number=7,
        )
