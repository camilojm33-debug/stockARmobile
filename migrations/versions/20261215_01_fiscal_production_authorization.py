"""Per-company ARCA production authorization.

Revision ID: 20261215_01_fiscal_prod_auth
Revises: 20261203_01_fiscal_guards
"""

from alembic import op
import sqlalchemy as sa

revision = "20261215_01_fiscal_prod_auth"
down_revision = "20261203_01_fiscal_guards"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {column["name"] for column in inspector.get_columns("companies")}
    with op.batch_alter_table("companies") as batch:
        if "fiscal_production_enabled" not in existing:
            batch.add_column(sa.Column("fiscal_production_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "fiscal_production_enabled_at" not in existing:
            batch.add_column(sa.Column("fiscal_production_enabled_at", sa.DateTime(), nullable=True))
        if "fiscal_production_enabled_by_user_id" not in existing:
            batch.add_column(sa.Column("fiscal_production_enabled_by_user_id", sa.Integer(), nullable=True))
        if "fiscal_production_reason" not in existing:
            batch.add_column(sa.Column("fiscal_production_reason", sa.Text(), nullable=True))
        if "fiscal_production_updated_at" not in existing:
            batch.add_column(sa.Column("fiscal_production_updated_at", sa.DateTime(), nullable=True))

    # Keep the database default as false for legacy inserts and migrations that
    # create companies after this revision. Application code can still override
    # the field only through explicit SuperAdmin authorization.

    inspector = sa.inspect(bind)
    if not inspector.has_table("fiscal_production_authorizations"):
        op.create_table(
            "fiscal_production_authorizations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("previous_status", sa.Boolean(), nullable=False),
            sa.Column("authorized_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=False),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_fiscal_production_authorizations_company_id", "fiscal_production_authorizations", ["company_id"])
        op.create_index("ix_fiscal_production_authorizations_authorized_by_user_id", "fiscal_production_authorizations", ["authorized_by_user_id"])
        op.create_index("ix_fiscal_production_authorizations_created_at", "fiscal_production_authorizations", ["created_at"])


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("fiscal_production_authorizations"):
        op.drop_index("ix_fiscal_production_authorizations_created_at", table_name="fiscal_production_authorizations")
        op.drop_index("ix_fiscal_production_authorizations_authorized_by_user_id", table_name="fiscal_production_authorizations")
        op.drop_index("ix_fiscal_production_authorizations_company_id", table_name="fiscal_production_authorizations")
        op.drop_table("fiscal_production_authorizations")
    existing = {column["name"] for column in sa.inspect(bind).get_columns("companies")}
    with op.batch_alter_table("companies") as batch:
        for column in ("fiscal_production_updated_at", "fiscal_production_reason", "fiscal_production_enabled_by_user_id", "fiscal_production_enabled_at", "fiscal_production_enabled"):
            if column in existing:
                batch.drop_column(column)
