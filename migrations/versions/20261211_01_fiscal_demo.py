"""Create isolated internal fiscal demonstration documents.

Revision ID: 20261211_01_fiscal_demo
Revises: 20261209_01_fiscal_dual
"""
from alembic import op
import sqlalchemy as sa


revision = "20261211_01_fiscal_demo"
down_revision = "20261209_01_fiscal_dual"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("fiscal_demo_documents"):
        return

    op.create_table(
        "fiscal_demo_documents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "company_id",
            sa.Integer(),
            sa.ForeignKey("companies.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("request_key", sa.String(length=36), nullable=False),
        sa.Column("issuer_name_snapshot", sa.String(length=160), nullable=False),
        sa.Column("document_type", sa.String(length=24), nullable=False),
        sa.Column("receiver_name", sa.String(length=160), nullable=False),
        sa.Column("concept", sa.String(length=20), nullable=False, server_default="productos"),
        sa.Column("items_json", sa.Text(), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False, server_default="ARS"),
        sa.Column("net_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("vat_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("total_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="simulated"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("company_id", "request_key", name="uq_fiscal_demo_company_request"),
        sa.CheckConstraint(
            "document_type IN ('factura_a', 'factura_b', 'factura_c', 'presupuesto')",
            name="ck_fiscal_demo_document_type",
        ),
        sa.CheckConstraint("status = 'simulated'", name="ck_fiscal_demo_document_status"),
        sa.CheckConstraint(
            "net_amount >= 0 AND vat_amount >= 0 AND total_amount >= 0",
            name="ck_fiscal_demo_document_nonnegative_amounts",
        ),
    )
    op.create_index(
        "ix_fiscal_demo_documents_company_id",
        "fiscal_demo_documents",
        ["company_id"],
    )
    op.create_index(
        "ix_fiscal_demo_documents_created_by_user_id",
        "fiscal_demo_documents",
        ["created_by_user_id"],
    )
    op.create_index(
        "ix_fiscal_demo_documents_company_created",
        "fiscal_demo_documents",
        ["company_id", "created_at"],
    )


def downgrade():
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("fiscal_demo_documents"):
        return
    op.drop_table("fiscal_demo_documents")
