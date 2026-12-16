from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_product_excel_import_and_export_include_fiscal_iva_fields():
    source = (ROOT / "products.py").read_text(encoding="utf-8")
    export_start = source.index("def export_excel():")
    export_end = source.index('@bp.route("/import", methods=["POST"])', export_start)
    export = source[export_start:export_end]
    import_start = source.index("def import_excel():")
    import_end = source.index("\n\n@bp.", import_start)
    importer = source[import_start:import_end]

    for field in ("fiscal_iva_treatment", "fiscal_iva_rate_id", "fiscal_price_includes_iva"):
        assert field in export
        assert field in importer

    assert '"gravado", "exento", "no_gravado"' in importer
    assert "3, 4, 5, 6, 8 o 9" in importer
    assert "set_branch_stock_and_reconcile" in importer
    assert "ProductPriceHistory" in importer


def test_product_excel_import_help_explains_fiscal_columns_are_non_commercial():
    template = (ROOT / "templates/productos/index.html").read_text(encoding="utf-8")
    assert "tratamiento fiscal ARCA" in template
    assert "no cambian el precio comercial ni el stock" in template
