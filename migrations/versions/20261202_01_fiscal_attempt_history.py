"""Preserve rejected fiscal attempts while protecting active numbers.

Revision ID: 20261202_01_fiscal_attempts
Revises: 20261201_01_fiscal_sales
"""
from alembic import op
import sqlalchemy as sa

revision = "20261202_01_fiscal_attempts"
down_revision = "20261201_01_fiscal_sales"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("fiscal_documents") as batch:
        batch.drop_constraint("uq_fiscal_document_number", type_="unique")
    op.create_index(
        "uq_fiscal_document_active_number", "fiscal_documents",
        ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"],
        unique=True,
        sqlite_where=sa.text("status <> 'rejected'"),
        postgresql_where=sa.text("status <> 'rejected'"),
    )


def downgrade():
    bind = op.get_bind()
    duplicates = bind.execute(sa.text(
        "SELECT COUNT(*) FROM (SELECT connection_id, environment, cbte_tipo, pos_number, cbte_number "
        "FROM fiscal_documents GROUP BY connection_id, environment, cbte_tipo, pos_number, cbte_number "
        "HAVING COUNT(*) > 1) AS duplicate_numbers"
    )).scalar_one()
    if duplicates:
        raise RuntimeError("No se puede revertir la migración sin perder intentos fiscales históricos.")
    op.drop_index("uq_fiscal_document_active_number", table_name="fiscal_documents")
    with op.batch_alter_table("fiscal_documents") as batch:
        batch.create_unique_constraint(
            "uq_fiscal_document_number",
            ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"],
        )
