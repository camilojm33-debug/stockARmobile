"""Repair fiscal production authorization foreign keys and history nullability."""
from alembic import op
import sqlalchemy as sa

revision = "20261215_03_fiscal_auth_integrity"
down_revision = "20261215_02_merge_heads"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("companies")}
    fks = inspector.get_foreign_keys("companies")
    has_fk = any(
        fk.get("constrained_columns") == ["fiscal_production_enabled_by_user_id"]
        and fk.get("referred_table") == "users"
        for fk in fks
    )
    if "fiscal_production_enabled_by_user_id" in columns and not has_fk:
        with op.batch_alter_table("companies") as batch:
            batch.create_foreign_key(
                "fk_companies_fiscal_production_authorizer", "users",
                ["fiscal_production_enabled_by_user_id"], ["id"], ondelete="SET NULL",
            )

    inspector = sa.inspect(bind)
    if inspector.has_table("fiscal_production_authorizations"):
        cols = {c["name"]: c for c in inspector.get_columns("fiscal_production_authorizations")}
        authorizer = cols.get("authorized_by_user_id")
        if authorizer is not None and not authorizer.get("nullable", True):
            with op.batch_alter_table("fiscal_production_authorizations") as batch:
                batch.alter_column("authorized_by_user_id", existing_type=sa.Integer(), nullable=True)


def downgrade():
    # Keep these additive integrity guarantees; reverting can invalidate audit history.
    pass
