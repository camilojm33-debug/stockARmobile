"""Add separate public consent tokens for SaaS prospects."""
from alembic import op
import sqlalchemy as sa

revision = "20261003_01_saas_consent_tokens"
down_revision = "20261002_01_ai_marketing_campaign_delivery"
branch_labels = None
depends_on = None

def upgrade():
    with op.batch_alter_table("saas_lead_consents") as batch:
        batch.add_column(sa.Column("consent_token", sa.String(96), nullable=True))
        batch.create_unique_constraint("uq_saas_lead_consents_consent_token", ["consent_token"])
    op.create_index("ix_saas_lead_consents_consent_token", "saas_lead_consents", ["consent_token"], unique=False)

def downgrade():
    op.drop_index("ix_saas_lead_consents_consent_token", table_name="saas_lead_consents")
    with op.batch_alter_table("saas_lead_consents") as batch:
        batch.drop_constraint("uq_saas_lead_consents_consent_token", type_="unique")
        batch.drop_column("consent_token")
