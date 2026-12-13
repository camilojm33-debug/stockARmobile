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
    assert "checkoutPending" not in checkout  # the request remains represented by its stable idempotency token
    assert "request_id: requestUuid" in service_worker
    assert "operation_type: queued.operationType" in service_worker
    assert "function getCheckoutTokenStorageKey()" in cart_manager
    assert "stored.fingerprint === fingerprint" in cart_manager


def test_pos_sale_confirmation_does_not_present_pending_fiscal_document_as_issued():
    root = Path(__file__).resolve().parents[1]
    template = (root / "templates" / "ventas" / "success.html").read_text(encoding="utf-8")
    assert "{% if sale.requiere_comprobante and not sale.comprobante_emitido %}" in template
    assert "Comprobante fiscal pendiente de autorización" in template
    assert "todavía no se confirmó una autorización de ARCA ni se obtuvo un CAE" in template
    assert "El ticket comercial no reemplaza el PDF fiscal autorizado" in template
