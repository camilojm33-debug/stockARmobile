"""Persist POS QR creation before contacting Mercado Pago."""

from alembic import op
import sqlalchemy as sa

revision = "20261220_03_pos_qr_creation"
down_revision = "20261220_02_purchase_creation"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("pos_qr_creation_requests"):
        return
    op.create_table(
        "pos_qr_creation_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("payment_id", sa.Integer(), nullable=False),
        sa.Column("external_reference", sa.String(255), nullable=False),
        sa.Column("collector_id", sa.String(120), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("expected_json", sa.Text(), nullable=False),
        sa.Column("response_json", sa.Text()),
        sa.UniqueConstraint("request_key", name="uq_pos_qr_creation_request_key"),
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM pos_qr_creation_requests LIMIT 1")).first():
        raise RuntimeError("No se puede eliminar el registro de cobros QR no vacío.")
    op.drop_table("pos_qr_creation_requests")
