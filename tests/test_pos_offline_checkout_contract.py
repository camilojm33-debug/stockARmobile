from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_service_worker_returns_a_reference_when_a_checkout_is_queued():
    worker = (ROOT / "static/service-worker.js").read_text(encoding="utf-8")
    queue_start = worker.index("async function queueWhenOffline(")
    queue_end = worker.index("async function flushQueue(", queue_start)
    queue_handler = worker[queue_start:queue_end]

    assert "request_uuid: requestUuid" in queue_handler
    assert "status: 202" in queue_handler
    assert "await dbAdd(REQUEST_STORE, queued)" in queue_handler
    assert "await broadcastQueueStatus()" in queue_handler


def test_pos_does_not_treat_a_queued_or_accepted_pending_checkout_as_completed():
    cart_manager = (ROOT / "static/assets/js/cart-manager.js").read_text(encoding="utf-8")
    start = cart_manager.index("async function processCheckout()")
    end = cart_manager.index("function readMoneyInput(", start)
    checkout = cart_manager[start:end]

    queued_branch = checkout.index("if (data.queued === true || response.status === 202)")
    redirect = checkout.index("window.location.href = data.redirect_url")
    assert queued_branch < redirect
    assert "No confirma el cobro ni la emisión fiscal" in checkout
    assert "pos:checkout-queued" in checkout
    assert "if (!data.redirect_url)" in checkout


def test_checkout_clears_cart_only_after_durable_offline_queue_acknowledgement():
    cart_manager = (ROOT / "static/assets/js/cart-manager.js").read_text(encoding="utf-8")
    start = cart_manager.index("async function processCheckout()")
    end = cart_manager.index("function readMoneyInput(", start)
    checkout = cart_manager[start:end]

    queued_branch = checkout.index("if (data.queued === true || response.status === 202)")
    branch_end = checkout.index("if (!data.redirect_url)", queued_branch)
    branch = checkout[queued_branch:branch_end]
    assert "if (queuedOffline)" in branch
    assert "clearCart()" in branch
    assert "request_uuid" in branch
