"""Include ARCA fiscal integration in the existing Negocio plan."""

from alembic import op
import sqlalchemy as sa

revision = "20261224_01_arca_business_plan"
down_revision = "20261220_02_purchase_creation"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    row = bind.execute(
        sa.text("SELECT features_json FROM plans WHERE code = :code"),
        {"code": "business"},
    ).fetchone()
    if row is None:
        return

    features = str(row[0] or "")
    tokens = {
        item.strip().lower()
        for item in features.replace(";", ",").split(",")
        if item.strip()
    }
    if "all" in tokens or "arca" in tokens:
        return

    updated = f"{features.strip().rstrip(',')},arca".strip(",")
    bind.execute(
        sa.text("UPDATE plans SET features_json = :features WHERE code = :code"),
        {"features": updated, "code": "business"},
    )


def downgrade():
    # Entitlements can be edited by Super Admin after deployment. Preserve
    # current commercial configuration rather than deleting a later change.
    pass
