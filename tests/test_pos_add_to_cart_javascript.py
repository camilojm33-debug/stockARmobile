from pathlib import Path


def test_pos_inline_javascript_uses_api_branch_stock_without_python_syntax():
    root = Path(__file__).resolve().parents[1]
    template = (root / "templates" / "ventas" / "index.html").read_text(encoding="utf-8")

    invalid_js_expression = (
        "Number((product.branch_stock_display if "
        "product.branch_stock_display is defined else product.stock) || 0)"
    )

    # The POS search and barcode endpoints already return the active-branch
    # availability in the `stock` field. A Python/Jinja conditional inside
    # this JavaScript block prevents the entire inline POS script from parsing,
    # leaving every card's "Agregar" handler undefined.
    assert invalid_js_expression not in template
    assert template.count("Number(product.stock || 0)") == 3
    assert "function handleAddToCartClick(button)" in template
    assert "window.handleAddToCartClick = handleAddToCartClick;" in template
    assert "Factura E · Servicios al exterior (ARS)" in template
    assert "no significa que ARCA la haya autorizado ni que exista CAE" in template
    assert "Facturas E está limitada actualmente" not in template
    assert "Factura E está limitada actualmente a servicios en pesos argentinos" in template



def test_pos_keeps_cart_when_service_worker_queues_checkout_offline():
    root = Path(__file__).resolve().parents[1]
    cart_manager = (root / "static" / "assets" / "js" / "cart-manager.js").read_text(encoding="utf-8")
    service_worker = (root / "static" / "service-worker.js").read_text(encoding="utf-8")
    start = cart_manager.index("async function processCheckout()")
    end = cart_manager.index("\nfunction ", start + 1)
    checkout = cart_manager[start:end]

    queued_branch = checkout.index("response.status === 202 && data?.queued === true")
    queued_return = checkout.index("return;", queued_branch)
    clear_cart = checkout.index("clearCart();")
    redirect = checkout.index("window.location.href = data.redirect_url;")
    assert queued_branch < queued_return < clear_cart < redirect
    assert "data.request_id || payload.checkout_token" in checkout
    assert "X-Offline-Request-Id': payload.checkout_token" in checkout
    assert "X-Offline-User-Id': String(document.body?.dataset?.userId || '')" in checkout
    assert "X-Offline-Company-Id': String(document.body?.dataset?.companyId || '')" in checkout
    assert "request_id: requestUuid" in service_worker
    assert "operation_type: queued.operationType" in service_worker
    assert "function getCheckoutTokenStorageKey()" in cart_manager
    assert "stored.fingerprint === fingerprint" in cart_manager
    assert "checkout_token: ensureCheckoutToken()," not in cart_manager
    assert cart_manager.count("payload.checkout_token = ensureCheckoutToken(payload)") == 2


def test_pos_sale_confirmation_uses_persisted_arca_document_status_not_legacy_sale_flag():
    root = Path(__file__).resolve().parents[1]
    template = (root / "templates" / "ventas" / "success.html").read_text(encoding="utf-8")
    sales_routes = (root / "sales.py").read_text(encoding="utf-8")
    assert "{% if sale.requiere_comprobante %}" in template
    assert "authorized_fiscal_document" in template
    assert "authorized_fiscal_document.environment == 'homologacion'" in template
    assert "Comprobante autorizado en HOMOLOGACIÓN" in template
    assert "Comprobante autorizado por ARCA en PRODUCCIÓN" in template
    assert "no tiene validez fiscal para una operación real" in template
    assert "pending_fiscal_document.status == 'unknown'" in template
    assert "latest_fiscal_document.status == 'rejected'" in template
    assert "No entregues este ticket ni el PDF de la venta como factura fiscal" in template
    assert "FiscalDocument.query.filter_by(" in sales_routes
    assert 'source_type="sale"' in sales_routes
    assert "authorized_fiscal_document=authorized_fiscal_document" in sales_routes
    assert "pending_fiscal_document=pending_fiscal_document" in sales_routes



def test_local_print_bridge_declares_loopback_address_space_from_user_action():
    root = Path(__file__).resolve().parents[1]
    ticket_template = (root / "templates" / "ventas" / "ticket.html").read_text(encoding="utf-8")
    assert "targetAddressSpace: 'loopback'" in ticket_template
    assert "mode: 'cors'" in ticket_template
    assert "STOCKARMOBILE_PRINT_AGENT + '/health'" in ticket_template
    assert "STOCKARMOBILE_PRINT_AGENT + '/print'" in ticket_template
    assert "window.stockarmobile" not in ticket_template
    assert "Red de bucle invertido" in ticket_template
