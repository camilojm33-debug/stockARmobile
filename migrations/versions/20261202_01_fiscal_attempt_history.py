"""Preserve rejected fiscal attempts while protecting active numbers.

Revision ID: 20261202_01_fiscal_attempts
Revises: 20261201_01_fiscal_sales
"""
import re

from alembic import op
import sqlalchemy as sa

revision = "20261202_01_fiscal_attempts"
down_revision = "20261201_01_fiscal_sales"
branch_labels = None
depends_on = None


def _is_active_number_predicate(predicate):
    normalized = str(predicate if predicate is not None else "").lower()
    normalized = re.sub(r"::(?:text|character varying|varchar(?:\(\d+\))?)", "", normalized)
    normalized = re.sub(r"""[\s()"']""", "", normalized)
    return normalized in {"status<>rejected", "status!=rejected"}


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("fiscal_documents"):
        raise RuntimeError("No se puede habilitar el historial fiscal sin la tabla fiscal_documents.")

    # Older installs created the connection-scoped index. A database whose
    # current SQLAlchemy metadata already reflects dual profiles may have the
    # newer issuer-scoped index before this historical migration is replayed.
    # Both preserve the required partial uniqueness invariant; migration
    # 20261209 later converges older indexes to issuer scope.
    connection_number_columns = ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"]
    issuer_number_columns = ["issuer_cuit", "environment", "cbte_tipo", "pos_number", "cbte_number"]
    constraints = inspector.get_unique_constraints("fiscal_documents")
    indexes = inspector.get_indexes("fiscal_documents")
    target = next((index for index in indexes if index.get("name") == "uq_fiscal_document_active_number"), None)
    if target is not None:
        if target.get("column_names") not in (connection_number_columns, issuer_number_columns) or not target.get("unique"):
            raise RuntimeError("El índice uq_fiscal_document_active_number existe con una definición incompatible.")
        dialect_options = target.get("dialect_options", {})
        predicate = dialect_options.get("postgresql_where")
        if predicate is None:
            predicate = dialect_options.get("sqlite_where")
        if not _is_active_number_predicate(predicate):
            raise RuntimeError("El índice uq_fiscal_document_active_number no excluye únicamente los rechazos.")

    legacy_constraint = next(
        (constraint for constraint in constraints if constraint.get("name") == "uq_fiscal_document_number"),
        None,
    )
    legacy_constraint_by_columns = next(
        (constraint for constraint in constraints if constraint.get("column_names") == connection_number_columns),
        None,
    )
    for constraint in (legacy_constraint, legacy_constraint_by_columns):
        if constraint is not None:
            with op.batch_alter_table("fiscal_documents") as batch:
                batch.drop_constraint(constraint["name"], type_="unique")
            break
    else:
        legacy_index = next(
            (
                index for index in indexes
                if index.get("name") != "uq_fiscal_document_active_number"
                and index.get("unique")
                and index.get("column_names") == connection_number_columns
            ),
            None,
        )
        if legacy_index is not None:
            op.drop_index(legacy_index["name"], table_name="fiscal_documents")

    if target is None:
        op.create_index(
            "uq_fiscal_document_active_number", "fiscal_documents",
            connection_number_columns,
            unique=True,
            sqlite_where=sa.text("status <> 'rejected'"),
            postgresql_where=sa.text("status <> 'rejected'"),
        )


def downgrade():
    bind = op.get_bind()
    duplicates = bind.execute(sa.text(
        "SELECT COUNT(*) FROM (SELECT connection_id, environment, cbte_tipo, pos_number, cbte_number "
        "FROM fiscal_documents GROUP BY connection_id, environment, cbte_tipo, pos_number, cbte_number "
        "HAVING COUNT(*) > 1) AS duplicate_numbers"
    )).scalar_one()
    if duplicates:
        raise RuntimeError("No se puede revertir la migración sin perder intentos fiscales históricos.")
    op.drop_index("uq_fiscal_document_active_number", table_name="fiscal_documents")
    with op.batch_alter_table("fiscal_documents") as batch:
        batch.create_unique_constraint(
            "uq_fiscal_document_number",
            ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"],
        )
