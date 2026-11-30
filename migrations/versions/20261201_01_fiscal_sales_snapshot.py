"""Add fiscal master data and immutable sales tax snapshots.

Revision ID: 20261201_01_fiscal_sales_snapshot
Revises: 20261130_01_fiscal_gateway
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa

revision = "20261201_01_fiscal_sales_snapshot"
down_revision = "20261130_01_fiscal_gateway"
branch_labels = None
depends_on = None


def _columns(table):
    if not sa.inspect(op.get_bind()).has_table(table):
        return set()
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def _add(table, name, column):
    if name not in _columns(table):
        op.add_column(table, column)


def upgrade():
    # Product fiscal treatment is independent from the existing commercial tax
    # percentage. Existing products remain unconfigured until an administrator
    # explicitly classifies them.
    _add("products", "fiscal_iva_treatment", sa.Column("fiscal_iva_treatment", sa.String(20), nullable=True))
    _add("products", "fiscal_iva_rate_id", sa.Column("fiscal_iva_rate_id", sa.Integer(), nullable=True))
    _add("products", "fiscal_price_includes_iva", sa.Column("fiscal_price_includes_iva", sa.Boolean(), nullable=True))

    _add("clients", "fiscal_legal_name", sa.Column("fiscal_legal_name", sa.String(200), nullable=True))
    _add("clients", "fiscal_doc_type", sa.Column("fiscal_doc_type", sa.Integer(), nullable=True))
    _add("clients", "fiscal_doc_number", sa.Column("fiscal_doc_number", sa.String(20), nullable=True))
    _add("clients", "fiscal_iva_condition_id", sa.Column("fiscal_iva_condition_id", sa.Integer(), nullable=True))

    # Snapshots are nullable to preserve legacy sales. The fiscal builder will
    # refuse to authorize older sales or any line with incomplete tax metadata.
    _add("sales", "fiscal_receiver_snapshot_json", sa.Column("fiscal_receiver_snapshot_json", sa.Text(), nullable=True))
    _add("sales", "fiscal_snapshot_captured_at", sa.Column("fiscal_snapshot_captured_at", sa.DateTime(), nullable=True))
    _add("sale_items", "fiscal_iva_treatment_snapshot", sa.Column("fiscal_iva_treatment_snapshot", sa.String(20), nullable=True))
    _add("sale_items", "fiscal_iva_rate_id_snapshot", sa.Column("fiscal_iva_rate_id_snapshot", sa.Integer(), nullable=True))
    _add("sale_items", "fiscal_price_includes_iva_snapshot", sa.Column("fiscal_price_includes_iva_snapshot", sa.Boolean(), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table, names in (
        ("sale_items", ("fiscal_price_includes_iva_snapshot", "fiscal_iva_rate_id_snapshot", "fiscal_iva_treatment_snapshot")),
        ("sales", ("fiscal_snapshot_captured_at", "fiscal_receiver_snapshot_json")),
        ("clients", ("fiscal_iva_condition_id", "fiscal_doc_number", "fiscal_doc_type", "fiscal_legal_name")),
        ("products", ("fiscal_price_includes_iva", "fiscal_iva_rate_id", "fiscal_iva_treatment")),
    ):
        if table not in inspector.get_table_names():
            continue
        existing = {item["name"] for item in inspector.get_columns(table)}
        for name in names:
            if name in existing:
                op.drop_column(table, name)
