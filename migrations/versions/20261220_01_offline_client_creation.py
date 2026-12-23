"""Persist idempotent offline client creation requests."""

from alembic import op
import sqlalchemy as sa

revision = "20261220_01_offline_client"
down_revision = "20261215_04_fiscal_preflight"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("offline_client_creations"):
        return
    op.create_table(
        "offline_client_creations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("response_location", sa.String(512), nullable=False),
        sa.UniqueConstraint(
            "company_id", "request_key",
            name="uq_offline_client_creation_company_key",
        ),
    )


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM offline_client_creations LIMIT 1")).first():
        raise RuntimeError("No se puede eliminar el registro de solicitudes offline no vacío.")
    op.drop_table("offline_client_creations")
