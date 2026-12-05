"""Enforce tenant ownership across fiscal relationships without rewriting history."""
from alembic import op
import sqlalchemy as sa

revision = "20261204_01_fiscal_tenant_fk"
down_revision = "20261203_01_fiscal_guards"
branch_labels = None
depends_on = None

CONNECTION_TABLES = ("fiscal_credentials", "fiscal_auth_tickets", "fiscal_points_of_sale", "fiscal_documents", "fiscal_document_events")
FOREIGN_KEYS = (
    ("fiscal_credentials", "fk_fiscal_credential_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"], "CASCADE"),
    ("fiscal_auth_tickets", "fk_fiscal_ticket_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"], "CASCADE"),
    ("fiscal_points_of_sale", "fk_fiscal_pos_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"], "CASCADE"),
    ("fiscal_documents", "fk_fiscal_document_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"], "RESTRICT"),
    ("fiscal_document_events", "fk_fiscal_event_tenant", "fiscal_connections", ["connection_id", "company_id"], ["id", "company_id"], "CASCADE"),
    ("fiscal_points_of_sale", "fk_fiscal_pos_branch_tenant", "branches", ["branch_id", "company_id"], ["id", "company_id"], None),
    ("fiscal_documents", "fk_fiscal_document_branch_tenant", "branches", ["branch_id", "company_id"], ["id", "company_id"], None),
    ("fiscal_document_events", "fk_fiscal_event_document_tenant", "fiscal_documents", ["fiscal_document_id", "connection_id", "company_id"], ["id", "connection_id", "company_id"], "CASCADE"),
)
UNIQUE_KEYS = (
    ("fiscal_connections", "uq_fiscal_connection_tenant", ["id", "company_id"]),
    ("branches", "uq_branch_tenant", ["id", "company_id"]),
    ("fiscal_documents", "uq_fiscal_document_tenant", ["id", "connection_id", "company_id"]),
)


def upgrade():
    bind = op.get_bind()
    for table in CONNECTION_TABLES:
        count = bind.execute(sa.text(
            f"SELECT COUNT(*) FROM {table} AS child LEFT JOIN fiscal_connections AS parent "
            "ON parent.id = child.connection_id AND parent.company_id = child.company_id WHERE parent.id IS NULL"
        )).scalar_one()
        if count:
            raise RuntimeError(f"Integridad fiscal: {table} contiene {count} relaciones de empresa inconsistentes; revisar manualmente.")
    for table in ("fiscal_points_of_sale", "fiscal_documents"):
        count = bind.execute(sa.text(
            f"SELECT COUNT(*) FROM {table} AS child LEFT JOIN branches AS parent "
            "ON parent.id = child.branch_id AND parent.company_id = child.company_id "
            "WHERE child.branch_id IS NOT NULL AND parent.id IS NULL"
        )).scalar_one()
        if count:
            raise RuntimeError(f"Integridad fiscal: {table} contiene {count} sucursales inconsistentes; revisar manualmente.")
    count = bind.execute(sa.text(
        "SELECT COUNT(*) FROM fiscal_document_events AS child LEFT JOIN fiscal_documents AS parent "
        "ON parent.id = child.fiscal_document_id AND parent.connection_id = child.connection_id "
        "AND parent.company_id = child.company_id WHERE child.fiscal_document_id IS NOT NULL AND parent.id IS NULL"
    )).scalar_one()
    if count:
        raise RuntimeError(f"Integridad fiscal: hay {count} eventos con documentos inconsistentes; revisar manualmente.")

    if bind.dialect.name == "postgresql":
        for table, name, columns in UNIQUE_KEYS:
            if name not in {item["name"] for item in sa.inspect(bind).get_unique_constraints(table)}:
                op.create_unique_constraint(name, table, columns)
        for table, name, parent, columns, parent_columns, ondelete in FOREIGN_KEYS:
            if name not in {item["name"] for item in sa.inspect(bind).get_foreign_keys(table)}:
                op.create_foreign_key(name, table, parent, columns, parent_columns, ondelete=ondelete)
        return
    if bind.dialect.name == "sqlite":
        for table, name, parent, columns, parent_columns, _ in FOREIGN_KEYS:
            comparisons = " AND ".join(f"parent.{parent_column} = NEW.{column}" for column, parent_column in zip(columns, parent_columns))
            condition = f"NEW.{columns[0]} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {parent} AS parent WHERE {comparisons})"
            for operation in ("INSERT", "UPDATE"):
                op.execute(f"CREATE TRIGGER {name}_{operation.lower()} BEFORE {operation} ON {table} WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Fiscal tenant relationship mismatch'); END")
        return
    raise RuntimeError("La integridad fiscal multiempresa requiere PostgreSQL o SQLite.")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for table, name, *_ in reversed(FOREIGN_KEYS):
            op.drop_constraint(name, table, type_="foreignkey")
        for table, name, _ in reversed(UNIQUE_KEYS):
            op.drop_constraint(name, table, type_="unique")
    elif bind.dialect.name == "sqlite":
        for _table, name, *_ in FOREIGN_KEYS:
            for operation in ("insert", "update"):
                op.execute(f"DROP TRIGGER {name}_{operation}")
    else:
        raise RuntimeError("La reversión fiscal requiere PostgreSQL o SQLite.")