from types import SimpleNamespace
import json

import pytest

from app import _plan_feature_flags


def test_plan_feature_flags_include_wholesale_and_supplier_purchases():
    flags = _plan_feature_flags(SimpleNamespace(
        features_json="compras,wholesale_pricing,promotions,pricing_controller,arca",
        max_users=8,
        max_products=12000,
        max_clients=12000,
    ))

    assert flags["compras"] is True
    assert flags["mayoristas"] is True
    assert flags["promociones"] is True
    assert flags["controlador_precios"] is True
    assert flags["arca"] is True


@pytest.mark.parametrize(
    ("path", "expected_heading", "canonical"),
    [
        (
            "/precios-mayoristas-para-comercios",
            "Precios mayoristas para vender por volumen sin perder el control",
            "precios-mayoristas-para-comercios",
        ),
        (
            "/sistema-de-promociones-comerciales",
            "Creá promociones claras para impulsar las ventas de tu comercio",
            "sistema-de-promociones-comerciales",
        ),
        (
            "/control-global-de-precios",
            "Actualizá muchos precios de una vez, con controles antes de confirmar",
            "control-global-de-precios",
        ),
    ],
)
def test_commercial_tool_seo_pages_are_public_and_have_unique_metadata(app, path, expected_heading, canonical):
    response = app.test_client().get(path)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert expected_heading in body
    assert f"/{canonical}" in body
    assert 'name="description"' in body
    schema_start = body.index('<script type="application/ld+json">') + len('<script type="application/ld+json">')
    schema_end = body.index("</script>", schema_start)
    json.loads(body[schema_start:schema_end])
    assert "Comenzar prueba gratuita" in body


def test_landing_shows_current_ai_plan_prices_and_separates_them_from_management_plans(app):
    response = app.test_client().get("/")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'id="planes-ia"' in body
    assert "Planes IA" in body
    assert "$13.662 / mes" in body
    assert "$57.468 / mes" in body
    assert "$81.468 / mes" in body
    assert "$206.868 / mes" in body
    assert "15.000 interacciones IA por mes" in body
    assert "Consultar este plan" in body


def test_paid_saas_plan_bootstrap_prices_are_increased_twenty_percent():
    from services.plan_service import PlanService

    prices = {row["code"]: row["price"] for row in PlanService.PLAN_CATALOG}
    assert prices["trial"] == 0
    assert prices["entrepreneur"] == 15598.80
    assert prices["business"] == 35998.80
    assert prices["premium"] == 65998.80
    features = {row["code"]: row["features_json"].split(",") for row in PlanService.PLAN_CATALOG}
    assert "arca" in features["business"]
    assert features["premium"] == ["all"]


def test_landing_promotes_commercial_tools_and_plan_comparison(app):
    response = app.test_client().get("/")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "herramientas-comerciales" in body
    assert "Precios mayoristas" in body
    assert "Controlador de promociones" in body
    assert "Control global de precios" in body
    assert "Compras a proveedores" in body
    assert "Facturá con ARCA desde el plan Negocio" in body
    assert "Facturación electrónica ARCA" in body
    assert "Offline en funciones compatibles" in body
    assert "¿Qué funciones puedo usar sin conexión?" in body
    assert "checkout y los cobros QR requieren conexión" in body
    assert "/precios-mayoristas-para-comercios" in body
    assert 'href="#video-demo"' in body
    assert "Ver demo en video" in body
    assert 'href="/auth/demo"' not in body

@pytest.mark.parametrize(
    "path",
    [
        "/software-para-ferreterias",
        "/software-para-corralones",
        "/sistema-para-kioscos",
        "/sistema-para-supermercados",
        "/sistema-de-presupuestos",
        "/control-de-stock",
        "/precios-mayoristas-para-comercios",
        "/sistema-de-promociones-comerciales",
        "/control-global-de-precios",
    ],
)
def test_public_demo_ctas_use_read_only_video_instead_of_shared_demo(app, path):
    response = app.test_client().get(path)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'href="/#video-demo"' in body
    assert "/auth/demo" not in body
    assert "Ver demo en video" in body

def test_landing_hero_float_cards_are_positioned_inside_the_product_visual(app):
    from html.parser import HTMLParser

    class HeroCardParentParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.div_stack = []
            self.parents = {}

        def handle_starttag(self, tag, attrs):
            if tag != "div":
                return
            classes = dict(attrs).get("class", "")
            if "hero-float-card-a" in classes:
                self.parents["hero-float-card-a"] = next(
                    (item for item in reversed(self.div_stack) if "hero-product-visual" in item),
                    None,
                )
            if "hero-float-card-b" in classes:
                self.parents["hero-float-card-b"] = next(
                    (item for item in reversed(self.div_stack) if "hero-product-visual" in item),
                    None,
                )
            self.div_stack.append(classes)

        def handle_endtag(self, tag):
            if tag == "div" and self.div_stack:
                self.div_stack.pop()

    response = app.test_client().get("/")
    assert response.status_code == 200

    parser = HeroCardParentParser()
    parser.feed(response.get_data(as_text=True))

    assert parser.parents == {
        "hero-float-card-a": "hero-product-visual",
        "hero-float-card-b": "hero-product-visual",
    }

    from pathlib import Path

    landing_css = (
        Path(__file__).resolve().parents[1] / "static" / "assets" / "css" / "landing-v3.css"
    ).read_text(encoding="utf-8")
    assert ".landing-hero .hero-product-visual" in landing_css
    assert "width: min(100%, 620px);" in landing_css
    assert "transform: none;" in landing_css
    assert "left: 18px;" in landing_css
    assert "right: 18px;" in landing_css
    assert "bottom: 18px;" in landing_css
    assert "top: 34px;" in landing_css

