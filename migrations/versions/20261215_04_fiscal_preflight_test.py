"""Add persisted ARCA production connectivity-test evidence."""
from alembic import op
import sqlalchemy as sa

revision = "20261215_04_fiscal_preflight_test"
down_revision = "20261215_03_fiscal_auth_integrity"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("fiscal_connections"):
        return
    existing = {column["name"] for column in inspector.get_columns("fiscal_connections")}
    with op.batch_alter_table("fiscal_connections") as batch:
        if "last_successful_test_at" not in existing:
            batch.add_column(sa.Column("last_successful_test_at", sa.DateTime(), nullable=True))
        if "last_successful_test_fingerprint" not in existing:
            batch.add_column(sa.Column("last_successful_test_fingerprint", sa.String(length=128), nullable=True))

    inspector = sa.inspect(bind)
    if inspector.has_table("fiscal_auth_tickets"):
        ticket_columns = {column["name"] for column in inspector.get_columns("fiscal_auth_tickets")}
        with op.batch_alter_table("fiscal_auth_tickets") as batch:
            if "certificate_fingerprint" not in ticket_columns:
                batch.add_column(sa.Column("certificate_fingerprint", sa.String(length=128), nullable=True))


def downgrade():
    # Retain successful verification evidence during rollback to avoid erasing
    # operational audit state. The added nullable columns are backward-safe.
    pass
