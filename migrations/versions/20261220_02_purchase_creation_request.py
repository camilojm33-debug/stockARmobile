"""Persist purchase creation idempotency records."""

from alembic import op
import sqlalchemy as sa

revision = "20261220_02_purchase_creation"
down_revision = "20261220_01_offline_client"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("purchase_creation_requests"):
        return
    op.create_table(
        "purchase_creation_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("purchase_id", sa.Integer(), nullable=True),
        sa.Column("purchase_date", sa.DateTime(), nullable=True),
        sa.Column("response_location", sa.String(512), nullable=False),
        sa.UniqueConstraint("request_key", name="uq_purchase_creation_request_key"),
    )


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM purchase_creation_requests LIMIT 1")).first():
        raise RuntimeError("No se puede eliminar el registro de solicitudes de compra no vacío.")
    op.drop_table("purchase_creation_requests")
