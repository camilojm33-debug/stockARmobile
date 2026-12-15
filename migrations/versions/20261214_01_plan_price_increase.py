"""Increase all paid StockArMobile plans by 20% and preserve pending commercial checkout amounts.

Revision ID: 20261214_01_plan_price_increase
Revises: 20261211_01_fiscal_demo
"""
from alembic import op
import sqlalchemy as sa


revision = "20261214_01_plan_price_increase"
down_revision = "20261211_01_fiscal_demo"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("saas_commercial_checkouts"):
        columns = {column["name"] for column in inspector.get_columns("saas_commercial_checkouts")}
        if "amount_ars" not in columns:
            op.add_column(
                "saas_commercial_checkouts",
                sa.Column("amount_ars", sa.Numeric(18, 2), nullable=True),
            )
        if inspector.has_table("plans"):
            bind.execute(sa.text(
                """
                UPDATE saas_commercial_checkouts AS checkout
                SET amount_ars = plans.price
                FROM plans
                WHERE checkout.plan_id = plans.id
                  AND checkout.amount_ars IS NULL
                """
            ))

    if inspector.has_table("plans"):
        # One Alembic-tracked run. All paid plans (including inactive/custom plans) are uplifted;
        # free/trial plans are explicitly excluded.
        bind.execute(sa.text(
            """
            UPDATE plans
            SET price = ROUND(price * 1.20, 2)
            WHERE COALESCE(price, 0) > 0
              AND LOWER(COALESCE(code, '')) <> 'trial'
            """
        ))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("plans"):
        bind.execute(sa.text(
            """
            UPDATE plans
            SET price = ROUND(price / 1.20, 2)
            WHERE COALESCE(price, 0) > 0
              AND LOWER(COALESCE(code, '')) <> 'trial'
            """
        ))
    if inspector.has_table("saas_commercial_checkouts"):
        columns = {column["name"] for column in inspector.get_columns("saas_commercial_checkouts")}
        if "amount_ars" in columns:
            op.drop_column("saas_commercial_checkouts", "amount_ars")
