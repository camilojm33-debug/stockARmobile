from pathlib import Path


def test_ai_catalog_uses_the_twenty_percent_price_increase_as_numeric_ars_values():
    from services.ai_agent.subscription_service import AISubscriptionService
    from services.ai_agent.usage_service import AI_PLAN_BY_CODE

    expected = {
        "inicio": 13662,
        "vendedor": 57468,
        "negocio": 81468,
        "pro": 206868,
    }
    for code, amount in expected.items():
        assert AI_PLAN_BY_CODE[code]["price_ars"] == amount
        assert AISubscriptionService.plan_amount_ars(code) == float(amount)


def test_ai_plan_checkout_keeps_qr_and_automatic_mercado_pago_choices():
    html = Path("templates/ai_agents/index.html").read_text(encoding="utf-8")

    assert "Pagar este mes con QR" in html
    assert "Suscripción mensual automática" in html


def test_ia_pro_plan_presents_crm_as_included_feature():
    html = Path("templates/ai_agents/index.html").read_text(encoding="utf-8")

    assert '<span>CRM comercial</span>' in html
    assert '<td>CRM comercial</td><td>—</td><td>—</td><td>—</td><td>✓</td>' in html
    assert "segmentación y campañas de Marketing IA en borrador" in html


def test_ia_pro_crm_entitlement_is_still_enforced_by_plan_code():
    source = Path("services/ai_agent/usage_service.py").read_text(encoding="utf-8")

    assert 'if key == "crm" and plan["code"] != "pro":' in source
    assert "CRM comercial requiere IA PRO." in source


def test_ai_plan_comparison_matches_backend_rollback_entitlement():
    html = Path("templates/ai_agents/index.html").read_text(encoding="utf-8")

    assert '<tr><td>Rollback de precios</td><td>—</td><td>—</td><td>—</td><td>✓</td></tr>' in html
    assert '<tr><td>Rollback de precios</td><td>—</td><td>—</td><td>✓</td><td>✓</td></tr>' not in html
    assert html.count('<tr><td>Optimización de precios con IA</td>') == 1
