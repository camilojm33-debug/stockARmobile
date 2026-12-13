import base64
import http.client
import json
import threading
from io import BytesIO

from PIL import Image

import local_print_agent as print_agent
from local_print_agent import _build_ticket_bytes


def test_build_ticket_contains_sale_and_total():
    payload = _build_ticket_bytes(
        {
            "brand": "Mi Comercio",
            "sale_id": 520,
            "date": "2026-08-25 23:43",
            "customer": "Consumidor final",
            "payment_method": "Efectivo",
            "items": [
                {"name": "machimbre", "quantity": 1, "unit_price": 5600, "total": 5600},
                {"name": "coca", "quantity": 2, "unit_price": 5300, "total": 10600},
            ],
            "subtotal": 16200,
            "discount": 0,
            "surcharge": 0,
            "tax": 0,
            "total": 16200,
        }
    )
    assert b"Mi Comercio" in payload
    assert b"Venta: #520" in payload
    assert "machimbre: $5.600,00".encode("cp1252") in payload
    assert "2 x $5.300,00 = $10.600,00".encode("cp1252") in payload
    assert "TOTAL: $16.200,00".encode("cp1252") in payload
    assert payload.startswith(b"\x1b@")
    assert payload.endswith(b"\x1dV\x00")


def test_build_ticket_prints_branch_logo_as_escpos_raster():
    image = Image.new("RGB", (24, 12), "white")
    for x in range(5, 19):
        for y in range(3, 9):
            image.putpixel((x, y), (0, 0, 0))
    handle = BytesIO()
    image.save(handle, format="PNG")
    logo_url = "data:image/png;base64," + base64.b64encode(handle.getvalue()).decode("ascii")

    payload = _build_ticket_bytes({
        "brand": "Logo Test",
        "sale_id": 522,
        "logo_data_url": logo_url,
        "paper_size": "Ticket80",
        "items": [],
        "subtotal": 100,
        "discount": 0,
        "surcharge": 0,
        "tax": 0,
        "total": 100,
    })

    assert b"\x1dv0\x00" in payload
    assert b"Logo Test" in payload


def test_build_ticket_includes_originating_branch_details_and_footer():
    payload = _build_ticket_bytes(
        {
            "brand": "Sucursal Norte",
            "sale_id": 521,
            "date": "2026-11-09 14:30",
            "customer": "Consumidor final",
            "branch": "Sucursal Norte",
            "address": "Av. Norte 123, Fontana, Chaco",
            "phone": "3624111111",
            "whatsapp": "3624222222",
            "website": "www.comercio.test",
            "footer": "Gracias por comprar en Sucursal Norte",
            "items": [],
            "subtotal": 1000,
            "discount": 0,
            "surcharge": 0,
            "tax": 0,
            "total": 1000,
        }
    )

    decoded = payload.decode("cp1252")
    assert "Sucursal: Sucursal Norte" in decoded
    assert "Dirección: Av. Norte 123, Fontana, Chaco" in decoded
    assert "Teléfono: 3624111111" in decoded
    assert "WhatsApp: 3624222222" in decoded
    assert "Web: www.comercio.test" in decoded
    assert "Gracias por comprar en Sucursal Norte" in decoded



def _start_print_agent_server():
    server = print_agent.ThreadingHTTPServer(("127.0.0.1", 0), print_agent.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _post_print_agent(port, payload, *, origin=None, token=None):
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    if token:
        headers["X-StockAr-Print-Token"] = token
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("POST", "/print", body=json.dumps(payload), headers=headers)
        response = connection.getresponse()
        body = json.loads(response.read().decode("utf-8"))
        return response.status, response.getheader("Access-Control-Allow-Origin"), body
    finally:
        connection.close()


def test_print_agent_requires_device_token_before_printing(monkeypatch):
    monkeypatch.setattr(print_agent, "PRINT_AGENT_TOKEN", "")
    monkeypatch.setattr(print_agent, "ALLOWED_ORIGINS", {"https://www.stockarmobile.com"})
    server, thread = _start_print_agent_server()
    try:
        status, _allow_origin, body = _post_print_agent(
            server.server_address[1],
            {"printer_type": "network", "printer_host": "192.168.1.50", "printer_port": 9100, "ticket": {}},
            origin="https://www.stockarmobile.com",
        )
        assert status == 503
        assert "STOCKAR_PRINT_AGENT_TOKEN" in body["error"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_print_agent_rejects_untrusted_browser_origin(monkeypatch):
    monkeypatch.setattr(print_agent, "PRINT_AGENT_TOKEN", "unit-test-token")
    monkeypatch.setattr(print_agent, "ALLOWED_ORIGINS", {"https://www.stockarmobile.com"})
    server, thread = _start_print_agent_server()
    try:
        status, allow_origin, body = _post_print_agent(
            server.server_address[1],
            {"printer_type": "network", "printer_host": "192.168.1.50", "printer_port": 9100, "ticket": {}},
            origin="https://attacker.invalid",
            token="unit-test-token",
        )
        assert status == 403
        assert allow_origin is None
        assert "Origen no autorizado" in body["error"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_print_agent_refuses_browser_selected_network_destination(monkeypatch):
    monkeypatch.setattr(print_agent, "PRINT_AGENT_TOKEN", "unit-test-token")
    monkeypatch.setattr(print_agent, "ALLOWED_ORIGINS", {"https://www.stockarmobile.com"})
    monkeypatch.setattr(print_agent, "DEFAULT_NETWORK_HOST", "192.168.1.50")
    monkeypatch.setattr(print_agent, "DEFAULT_NETWORK_PORT", 9100)
    sent = []
    monkeypatch.setattr(print_agent, "_raw_print_network", lambda host, port, data: sent.append((host, port, data)))
    server, thread = _start_print_agent_server()
    try:
        status, allow_origin, body = _post_print_agent(
            server.server_address[1],
            {"printer_type": "network", "printer_host": "169.254.169.254", "printer_port": 9100, "ticket": {}},
            origin="https://www.stockarmobile.com",
            token="unit-test-token",
        )
        assert status == 400
        assert allow_origin == "https://www.stockarmobile.com"
        assert "no coincide" in body["error"]
        assert sent == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_print_agent_uses_only_preconfigured_network_printer(monkeypatch):
    monkeypatch.setattr(print_agent, "PRINT_AGENT_TOKEN", "unit-test-token")
    monkeypatch.setattr(print_agent, "ALLOWED_ORIGINS", {"https://www.stockarmobile.com"})
    monkeypatch.setattr(print_agent, "DEFAULT_NETWORK_HOST", "192.168.1.50")
    monkeypatch.setattr(print_agent, "DEFAULT_NETWORK_PORT", 9100)
    sent = []
    monkeypatch.setattr(print_agent, "_raw_print_network", lambda host, port, data: sent.append((host, port, data)))
    server, thread = _start_print_agent_server()
    try:
        status, allow_origin, body = _post_print_agent(
            server.server_address[1],
            {"printer_type": "network", "printer_host": "192.168.1.50", "printer_port": 9100, "ticket": {"sale_id": 1}},
            origin="https://www.stockarmobile.com",
            token="unit-test-token",
        )
        assert status == 200
        assert allow_origin == "https://www.stockarmobile.com"
        assert body == {"ok": True, "printed": True, "backend": "network"}
        assert len(sent) == 1
        assert sent[0][0:2] == ("192.168.1.50", 9100)
        assert sent[0][2].startswith(b"\x1b@")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_print_agent_rejects_unconfigured_windows_printer_queue(monkeypatch):
    monkeypatch.setattr(print_agent, "PRINT_AGENT_TOKEN", "unit-test-token")
    monkeypatch.setattr(print_agent, "ALLOWED_ORIGINS", {"https://www.stockarmobile.com"})
    monkeypatch.setattr(print_agent, "ALLOWED_PRINTER_NAMES", {"EPSON TM-T20III"})
    sent = []
    monkeypatch.setattr(print_agent, "_raw_print_windows", lambda name, data: sent.append((name, data)))
    server, thread = _start_print_agent_server()
    try:
        status, _allow_origin, body = _post_print_agent(
            server.server_address[1],
            {"printer_type": "windows", "printer_name": "Another printer", "ticket": {}},
            origin="https://www.stockarmobile.com",
            token="unit-test-token",
        )
        assert status == 400
        assert "no está en la lista" in body["error"]
        assert sent == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_print_agent_prints_only_an_explicitly_allowed_windows_queue(monkeypatch):
    monkeypatch.setattr(print_agent, "PRINT_AGENT_TOKEN", "unit-test-token")
    monkeypatch.setattr(print_agent, "ALLOWED_ORIGINS", {"https://www.stockarmobile.com"})
    monkeypatch.setattr(print_agent, "ALLOWED_PRINTER_NAMES", {"EPSON TM-T20III"})
    sent = []
    monkeypatch.setattr(print_agent, "_raw_print_windows", lambda name, data: sent.append((name, data)))
    server, thread = _start_print_agent_server()
    try:
        status, allow_origin, body = _post_print_agent(
            server.server_address[1],
            {"printer_type": "windows", "printer_name": "EPSON TM-T20III", "ticket": {"sale_id": 2}},
            origin="https://www.stockarmobile.com",
            token="unit-test-token",
        )
        assert status == 200
        assert allow_origin == "https://www.stockarmobile.com"
        assert body == {"ok": True, "printed": True, "backend": "windows"}
        assert len(sent) == 1
        assert sent[0][0] == "EPSON TM-T20III"
        assert sent[0][1].startswith(b"\\x1b@")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
