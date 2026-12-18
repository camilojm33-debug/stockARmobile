"""Resolve ARCA setup requirements from the tenant's enabled document types.

Business documents such as tickets, receipts, quotes and purchase orders are
managed locally by StockArMobile. Only enabled electronic fiscal documents
should drive WSFEv1/WSFEX setup requirements.
"""

DOMESTIC_WSFE_DOCUMENT_TYPES = frozenset({
    "factura_a",
    "factura_b",
    "factura_c",
    "nota_credito",
    "nota_debito",
})


def get_fiscal_setup_requirements(documents_enabled, issuer_iva_condition_id=None):
    """Return the ARCA services actually required by the enabled document set."""
    configured = documents_enabled if isinstance(documents_enabled, dict) else {}
    enabled = {
        str(key).strip().lower()
        for key, value in configured.items()
        if value
    }
    domestic_documents = sorted(enabled.intersection(DOMESTIC_WSFE_DOCUMENT_TYPES))
    factura_e_enabled = "factura_e" in enabled

    try:
        iva_condition_id = int(issuer_iva_condition_id)
    except (TypeError, ValueError):
        iva_condition_id = None

    # Monotributistas emit Factura E through ARCA Comprobantes en línea.
    # That external workflow must never make WSFEX a StockArMobile prerequisite.
    monotributo = iva_condition_id == 6
    requires_external_factura_e = factura_e_enabled and monotributo
    requires_wsfex = factura_e_enabled and not monotributo
    requires_wsfe = bool(domestic_documents)

    return {
        "enabled_document_types": sorted(enabled),
        "domestic_wsfe_document_types": domestic_documents,
        "factura_e_enabled": factura_e_enabled,
        "requires_wsfe": requires_wsfe,
        "requires_wsfex": requires_wsfex,
        "requires_external_factura_e": requires_external_factura_e,
        "requires_gateway": requires_wsfe or requires_wsfex,
        "issuer_is_monotributo": monotributo,
    }
