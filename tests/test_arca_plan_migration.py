from pathlib import Path
import runpy

from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import Plan, db


ROOT = Path(__file__).resolve().parents[1]


def test_arca_plan_migration_adds_feature_once_and_preserves_existing_features(app):
    plan = Plan(
        code="business",
        name="Negocio",
        price=35998.80,
        duration_days=30,
        max_users=8,
        max_products=12000,
        max_clients=12000,
        max_branches=1,
        features_json="inventario,ventas,wholesale_pricing",
        state="active",
        active=True,
    )
    db.session.add(plan)
    db.session.commit()

    migration = runpy.run_path(
        str(ROOT / "migrations" / "versions" / "20261224_01_arca_business_plan.py")
    )
    with db.engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration["upgrade"]()
            migration["upgrade"]()

    db.session.expire_all()
    refreshed = Plan.query.filter_by(code="business").one()
    tokens = [item.strip().lower() for item in refreshed.features_json.split(",") if item.strip()]
    assert "inventario" in tokens
    assert "ventas" in tokens
    assert "wholesale_pricing" in tokens
    assert tokens.count("arca") == 1
