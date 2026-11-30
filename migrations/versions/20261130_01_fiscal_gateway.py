"""Tenant-scoped ARCA fiscal gateway.

Revision ID: 20261130_01_fiscal_gateway
Revises: 20261123_02_lead_import_rows
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa

revision = "20261130_01_fiscal_gateway"
down_revision = "20261123_02_lead_import_rows"
branch_labels = None
depends_on = None


def _has_table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def _has_index(table, name):
    inspector = sa.inspect(op.get_bind())
    return any(item.get("name") == name for item in inspector.get_indexes(table))


def _index(name, table, columns, unique=False):
    if _has_table(table) and not _has_index(table, name):
        op.create_index(name, table, columns, unique=unique)


def upgrade():
    if not _has_table("fiscal_connections"):
        op.create_table(
            "fiscal_connections",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("mode", sa.String(16), nullable=False),
            sa.Column("environment", sa.String(16), nullable=False, server_default="homologacion"),
            sa.Column("issuer_cuit", sa.String(11), nullable=False),
            sa.Column("operator_cuit", sa.String(11)),
            sa.Column("service_name", sa.String(40), nullable=False, server_default="wsfe"),
            sa.Column("status", sa.String(24), nullable=False, server_default="pending_credentials"),
            sa.Column("delegation_confirmed_at", sa.DateTime()),
            sa.Column("issuance_lock_key", sa.String(128)),
            sa.Column("issuance_lock_acquired_at", sa.DateTime()),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("company_id", name="uq_fiscal_connections_company"),
        )
    _index("ix_fiscal_connections_company_id", "fiscal_connections", ["company_id"])
    _index("ix_fiscal_connections_status", "fiscal_connections", ["status"])

    if not _has_table("fiscal_credentials"):
        op.create_table(
            "fiscal_credentials",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("connection_id", sa.Integer(), sa.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False),
            sa.Column("encrypted_certificate", sa.LargeBinary(), nullable=False),
            sa.Column("encrypted_private_key", sa.LargeBinary(), nullable=False),
            sa.Column("key_version", sa.String(40), nullable=False),
            sa.Column("certificate_fingerprint", sa.String(128), nullable=False),
            sa.Column("certificate_subject", sa.String(500), nullable=False),
            sa.Column("certificate_cuit", sa.String(11), nullable=False),
            sa.Column("certificate_serial", sa.String(100)),
            sa.Column("certificate_not_before", sa.DateTime(), nullable=False),
            sa.Column("certificate_not_after", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("connection_id", name="uq_fiscal_credentials_connection"),
        )
    _index("ix_fiscal_credentials_company_id", "fiscal_credentials", ["company_id"])
    _index("ix_fiscal_credentials_connection_id", "fiscal_credentials", ["connection_id"])

    if not _has_table("fiscal_auth_tickets"):
        op.create_table(
            "fiscal_auth_tickets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("connection_id", sa.Integer(), sa.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False),
            sa.Column("environment", sa.String(16), nullable=False),
            sa.Column("service_name", sa.String(40), nullable=False),
            sa.Column("encrypted_token", sa.LargeBinary(), nullable=False),
            sa.Column("encrypted_sign", sa.LargeBinary(), nullable=False),
            sa.Column("key_version", sa.String(40), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("connection_id", "environment", "service_name", name="uq_fiscal_ticket_scope"),
        )
    _index("ix_fiscal_auth_tickets_company_id", "fiscal_auth_tickets", ["company_id"])
    _index("ix_fiscal_auth_tickets_connection_id", "fiscal_auth_tickets", ["connection_id"])
    _index("ix_fiscal_auth_tickets_expiry", "fiscal_auth_tickets", ["expires_at"])

    if not _has_table("fiscal_points_of_sale"):
        op.create_table(
            "fiscal_points_of_sale",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("connection_id", sa.Integer(), sa.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False),
            sa.Column("branch_id", sa.Integer(), sa.ForeignKey("branches.id", ondelete="SET NULL")),
            sa.Column("pos_number", sa.Integer(), nullable=False),
            sa.Column("description", sa.String(120)),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("connection_id", "pos_number", name="uq_fiscal_pos_connection_number"),
            sa.UniqueConstraint("connection_id", "branch_id", name="uq_fiscal_pos_connection_branch"),
        )
    _index("ix_fiscal_points_of_sale_company_id", "fiscal_points_of_sale", ["company_id"])
    _index("ix_fiscal_points_of_sale_connection_id", "fiscal_points_of_sale", ["connection_id"])
    _index("ix_fiscal_points_of_sale_branch_id", "fiscal_points_of_sale", ["branch_id"])
    _index("ix_fiscal_pos_company_active", "fiscal_points_of_sale", ["company_id", "active"])

    if not _has_table("fiscal_documents"):
        op.create_table(
            "fiscal_documents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("connection_id", sa.Integer(), sa.ForeignKey("fiscal_connections.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("branch_id", sa.Integer(), sa.ForeignKey("branches.id", ondelete="SET NULL")),
            sa.Column("source_type", sa.String(24), nullable=False, server_default="sale"),
            sa.Column("source_id", sa.Integer(), nullable=False),
            sa.Column("idempotency_key", sa.String(128), nullable=False),
            sa.Column("issuer_cuit", sa.String(11), nullable=False),
            sa.Column("environment", sa.String(16), nullable=False),
            sa.Column("cbte_tipo", sa.Integer(), nullable=False),
            sa.Column("pos_number", sa.Integer(), nullable=False),
            sa.Column("cbte_number", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column("receiver_doc_type", sa.Integer()),
            sa.Column("receiver_doc_number", sa.String(20)),
            sa.Column("currency_code", sa.String(3), nullable=False, server_default="PES"),
            sa.Column("exchange_rate", sa.Numeric(18, 6), nullable=False, server_default="1"),
            sa.Column("total_amount", sa.Numeric(18, 2), nullable=False),
            sa.Column("cae", sa.String(20)),
            sa.Column("cae_due_date", sa.Date()),
            sa.Column("result_code", sa.String(8)),
            sa.Column("observations_json", sa.Text()),
            sa.Column("request_payload_json", sa.Text()),
            sa.Column("request_fingerprint", sa.String(64), nullable=False),
            sa.Column("response_summary_json", sa.Text()),
            sa.Column("issued_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("authorized_at", sa.DateTime()),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("company_id", "idempotency_key", name="uq_fiscal_document_idempotency"),
            sa.UniqueConstraint("connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number", name="uq_fiscal_document_number"),
        )
    _index("ix_fiscal_documents_company_id", "fiscal_documents", ["company_id"])
    _index("ix_fiscal_documents_connection_id", "fiscal_documents", ["connection_id"])
    _index("ix_fiscal_documents_branch_id", "fiscal_documents", ["branch_id"])
    _index("ix_fiscal_documents_company_date", "fiscal_documents", ["company_id", "issued_at"])
    _index("ix_fiscal_documents_company_status", "fiscal_documents", ["company_id", "status"])
    _index("ix_fiscal_documents_source", "fiscal_documents", ["company_id", "source_type", "source_id"])

    if not _has_table("fiscal_document_events"):
        op.create_table(
            "fiscal_document_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("connection_id", sa.Integer(), sa.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False),
            sa.Column("fiscal_document_id", sa.Integer(), sa.ForeignKey("fiscal_documents.id", ondelete="CASCADE")),
            sa.Column("event_type", sa.String(40), nullable=False),
            sa.Column("summary", sa.String(500), nullable=False),
            sa.Column("details_json", sa.Text()),
            sa.Column("request_id", sa.String(64)),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
    _index("ix_fiscal_document_events_company_id", "fiscal_document_events", ["company_id"])
    _index("ix_fiscal_document_events_connection_id", "fiscal_document_events", ["connection_id"])
    _index("ix_fiscal_document_events_fiscal_document_id", "fiscal_document_events", ["fiscal_document_id"])
    _index("ix_fiscal_document_events_tenant_date", "fiscal_document_events", ["company_id", "created_at"])


def downgrade():
    bind = op.get_bind()
    for table in (
        "fiscal_document_events",
        "fiscal_documents",
        "fiscal_points_of_sale",
        "fiscal_auth_tickets",
        "fiscal_credentials",
        "fiscal_connections",
    ):
        if sa.inspect(bind).has_table(table):
            op.drop_table(table)
