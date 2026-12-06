"""Create tenant-scoped WSFEX export point-of-sale assignments.

Revision ID: 20261206_01_wsfex_export_pos
Revises: 20261204_01_fiscal_tenant_fk
"""
from alembic import op
import sqlalchemy as sa

revision = "20261206_01_wsfex_export_pos"
down_revision = "20261204_01_fiscal_tenant_fk"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("fiscal_export_points_of_sale"):
        return
    op.create_table(
        "fiscal_export_points_of_sale",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("connection_id", sa.Integer(), sa.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("branch_id", sa.Integer(), sa.ForeignKey("branches.id", ondelete="SET NULL")),
        sa.Column("pos_number", sa.Integer(), nullable=False),
        sa.Column("description", sa.String(120)),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("connection_id", "pos_number", name="uq_fiscal_export_pos_connection_number"),
        sa.UniqueConstraint("connection_id", "branch_id", name="uq_fiscal_export_pos_connection_branch"),
        sa.ForeignKeyConstraint(
            ["connection_id", "company_id"],
            ["fiscal_connections.id", "fiscal_connections.company_id"],
            name="fk_fiscal_export_pos_tenant",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["branch_id", "company_id"],
            ["branches.id", "branches.company_id"],
            name="fk_fiscal_export_pos_branch_tenant",
        ),
    )
    op.create_index(
        "ix_fiscal_export_pos_company_active",
        "fiscal_export_points_of_sale",
        ["company_id", "active"],
    )
    op.create_index(
        "ix_fiscal_export_points_of_sale_connection_id",
        "fiscal_export_points_of_sale",
        ["connection_id"],
    )
    op.create_index(
        "ix_fiscal_export_points_of_sale_branch_id",
        "fiscal_export_points_of_sale",
        ["branch_id"],
    )


def downgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("fiscal_export_points_of_sale"):
        op.drop_table("fiscal_export_points_of_sale")
