"""Allow independent own/delegated ARCA profiles per tenant.

Revision ID: 20261209_01_fiscal_dual_connections
Revises: 20261206_01_wsfex_export_pos
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_fiscal_dual"
down_revision = "20261206_01_wsfex_export_pos"
branch_labels = None
depends_on = None


CONNECTION_TRIGGER_NAMES = (
    "fk_fiscal_credential_tenant",
    "fk_fiscal_ticket_tenant",
    "fk_fiscal_pos_tenant",
    "fk_fiscal_document_tenant",
    "fk_fiscal_event_tenant",
)


def _drop_sqlite_connection_triggers():
    for name in CONNECTION_TRIGGER_NAMES:
        for operation in ("insert", "update"):
            op.execute(f"DROP TRIGGER IF EXISTS {name}_{operation}")


def _create_sqlite_connection_triggers():
    foreign_keys = (
        ("fiscal_credentials", "fk_fiscal_credential_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"]),
        ("fiscal_auth_tickets", "fk_fiscal_ticket_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"]),
        ("fiscal_points_of_sale", "fk_fiscal_pos_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"]),
        ("fiscal_documents", "fk_fiscal_document_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"]),
        ("fiscal_document_events", "fk_fiscal_event_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"]),
    )
    for table, name, parent, columns, parent_columns in foreign_keys:
        comparisons = " AND ".join(
            f"parent.{parent_column} = NEW.{column}"
            for column, parent_column in zip(columns, parent_columns)
        )
        condition = f"NEW.{columns[0]} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {parent} AS parent WHERE {comparisons})"
        for operation in ("INSERT", "UPDATE"):
            op.execute(
                f"CREATE TRIGGER {name}_{operation.lower()} BEFORE {operation} ON {table} "
                f"WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Fiscal tenant relationship mismatch'); END"
            )


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {item["name"] for item in inspector.get_columns("fiscal_connections")}
    if "is_selected" not in columns:
        op.add_column(
            "fiscal_connections",
            sa.Column("is_selected", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    # The pre-migration design permitted one row per company. Preserve it as
    # the selected profile before allowing additional mode/environment rows.
    bind.execute(sa.text("UPDATE fiscal_connections SET is_selected = TRUE WHERE is_selected = FALSE"))

    inspector = sa.inspect(bind)
    unique_constraints = inspector.get_unique_constraints("fiscal_connections")
    unique_indexes = inspector.get_indexes("fiscal_connections")
    if bind.dialect.name == "postgresql":
        if any(item.get("name") == "uq_fiscal_connections_company" for item in unique_constraints):
            op.drop_constraint("uq_fiscal_connections_company", "fiscal_connections", type_="unique")
        if not any(item.get("name") == "uq_fiscal_connection_company_mode_env" for item in sa.inspect(bind).get_unique_constraints("fiscal_connections")):
            op.create_unique_constraint(
                "uq_fiscal_connection_company_mode_env",
                "fiscal_connections",
                ["company_id", "mode", "environment"],
            )
        if not any(item.get("name") == "uq_fiscal_connection_selected_company" for item in sa.inspect(bind).get_indexes("fiscal_connections")):
            op.create_index(
                "uq_fiscal_connection_selected_company",
                "fiscal_connections",
                ["company_id"],
                unique=True,
                postgresql_where=sa.text("is_selected IS TRUE"),
            )
    elif bind.dialect.name == "sqlite":
        _drop_sqlite_connection_triggers()
        with op.batch_alter_table("fiscal_connections") as batch:
            if any(item.get("name") == "uq_fiscal_connections_company" for item in unique_constraints):
                batch.drop_constraint("uq_fiscal_connections_company", type_="unique")
            if not any(item.get("name") == "uq_fiscal_connection_company_mode_env" for item in unique_constraints):
                batch.create_unique_constraint(
                    "uq_fiscal_connection_company_mode_env",
                    ["company_id", "mode", "environment"],
                )
        _create_sqlite_connection_triggers()
        if not any(item.get("name") == "uq_fiscal_connection_selected_company" for item in sa.inspect(bind).get_indexes("fiscal_connections")):
            op.create_index(
                "uq_fiscal_connection_selected_company",
                "fiscal_connections",
                ["company_id"],
                unique=True,
                sqlite_where=sa.text("is_selected = 1"),
            )
    else:
        raise RuntimeError(f"El motor {bind.dialect.name} no admite perfiles fiscales múltiples.")

    # Invoice numbering belongs to the issuer/environment/POS/type identity,
    # not to the credential profile. This prevents own and delegated profiles
    # from reserving the same ARCA number.
    duplicates = bind.execute(sa.text(
        "SELECT COUNT(*) FROM (SELECT issuer_cuit, environment, cbte_tipo, pos_number, cbte_number "
        "FROM fiscal_documents WHERE status <> 'rejected' "
        "GROUP BY issuer_cuit, environment, cbte_tipo, pos_number, cbte_number "
        "HAVING COUNT(*) > 1) AS duplicate_numbers"
    )).scalar_one()
    if duplicates:
        raise RuntimeError(
            "Hay números fiscales activos duplicados entre conexiones. No se modificó el índice; "
            "conciliá esos intentos antes de habilitar perfiles múltiples."
        )
    doc_indexes = {item.get("name"): item for item in sa.inspect(bind).get_indexes("fiscal_documents")}
    current_index = doc_indexes.get("uq_fiscal_document_active_number")
    expected_columns = ["issuer_cuit", "environment", "cbte_tipo", "pos_number", "cbte_number"]
    if current_index is not None and current_index.get("column_names") != expected_columns:
        op.drop_index("uq_fiscal_document_active_number", table_name="fiscal_documents")
        current_index = None
    if current_index is None:
        op.create_index(
            "uq_fiscal_document_active_number",
            "fiscal_documents",
            expected_columns,
            unique=True,
            sqlite_where=sa.text("status <> 'rejected'"),
            postgresql_where=sa.text("status <> 'rejected'"),
        )


def downgrade():
    bind = op.get_bind()
    duplicate_companies = bind.execute(sa.text(
        "SELECT COUNT(*) FROM (SELECT company_id FROM fiscal_connections "
        "GROUP BY company_id HAVING COUNT(*) > 1) AS duplicates"
    )).scalar_one()
    if duplicate_companies:
        raise RuntimeError(
            "No se puede revertir a una conexión fiscal por empresa mientras existan perfiles adicionales. "
            "No se eliminó ni fusionó ningún perfil."
        )
    if bind.dialect.name == "postgresql":
        indexes = {item.get("name") for item in sa.inspect(bind).get_indexes("fiscal_connections")}
        if "uq_fiscal_connection_selected_company" in indexes:
            op.drop_index("uq_fiscal_connection_selected_company", table_name="fiscal_connections")
        constraints = sa.inspect(bind).get_unique_constraints("fiscal_connections")
        if any(item.get("name") == "uq_fiscal_connection_company_mode_env" for item in constraints):
            op.drop_constraint("uq_fiscal_connection_company_mode_env", "fiscal_connections", type_="unique")
        op.create_unique_constraint("uq_fiscal_connections_company", "fiscal_connections", ["company_id"])
        op.drop_column("fiscal_connections", "is_selected")
        document_indexes = {item.get("name"): item for item in sa.inspect(bind).get_indexes("fiscal_documents")}
        if "uq_fiscal_document_active_number" in document_indexes:
            op.drop_index("uq_fiscal_document_active_number", table_name="fiscal_documents")
        op.create_index(
            "uq_fiscal_document_active_number",
            "fiscal_documents",
            ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"],
            unique=True,
            postgresql_where=sa.text("status <> 'rejected'"),
        )
    elif bind.dialect.name == "sqlite":
        indexes = {item.get("name") for item in sa.inspect(bind).get_indexes("fiscal_connections")}
        if "uq_fiscal_connection_selected_company" in indexes:
            op.drop_index("uq_fiscal_connection_selected_company", table_name="fiscal_connections")
        _drop_sqlite_connection_triggers()
        with op.batch_alter_table("fiscal_connections") as batch:
            batch.drop_constraint("uq_fiscal_connection_company_mode_env", type_="unique")
            batch.create_unique_constraint("uq_fiscal_connections_company", ["company_id"])
            batch.drop_column("is_selected")
        _create_sqlite_connection_triggers()
        document_indexes = {item.get("name"): item for item in sa.inspect(bind).get_indexes("fiscal_documents")}
        if "uq_fiscal_document_active_number" in document_indexes:
            op.drop_index("uq_fiscal_document_active_number", table_name="fiscal_documents")
        op.create_index(
            "uq_fiscal_document_active_number",
            "fiscal_documents",
            ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"],
            unique=True,
            sqlite_where=sa.text("status <> 'rejected'"),
        )
    else:
        raise RuntimeError(f"El motor {bind.dialect.name} no admite esta reversión.")
