"""Merge the fiscal authorization and plan price migration heads.

Revision ID: 20261215_02_merge_heads
Revises: 20261214_01_plan_price_increase, 20261215_01_fiscal_prod_auth
"""

revision = "20261215_02_merge_heads"
down_revision = (
    "20261214_01_plan_price_increase",
    "20261215_01_fiscal_prod_auth",
)
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
