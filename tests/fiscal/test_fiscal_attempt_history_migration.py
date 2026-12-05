import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext


MIGRATION_PATH = (
    Path(__file__).parents[2]
    / "migrations"
    / "versions"
    / "20261202_01_fiscal_attempt_history.py"
)
spec = importlib.util.spec_from_file_location("fiscal_attempt_history_migration", MIGRATION_PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def _upgrade(connection):
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


@pytest.mark.parametrize(
    "legacy_schema",
    ["constraint", "index", "none", "already_current", "incorrect_partial_index"],
)
def test_fiscal_attempt_migration_handles_supported_and_invalid_source_schemas(legacy_schema):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE fiscal_documents ("
            "id INTEGER PRIMARY KEY, connection_id INTEGER NOT NULL, "
            "environment VARCHAR(16) NOT NULL, cbte_tipo INTEGER NOT NULL, "
            "pos_number INTEGER NOT NULL, cbte_number INTEGER NOT NULL, "
            "status VARCHAR(16) NOT NULL)"
        )
        columns = ["connection_id", "environment", "cbte_tipo", "pos_number", "cbte_number"]
        if legacy_schema == "constraint":
            connection.exec_driver_sql(
                "CREATE TABLE fiscal_documents_legacy ("
                "id INTEGER PRIMARY KEY, connection_id INTEGER NOT NULL, "
                "environment VARCHAR(16) NOT NULL, cbte_tipo INTEGER NOT NULL, "
                "pos_number INTEGER NOT NULL, cbte_number INTEGER NOT NULL, "
                "status VARCHAR(16) NOT NULL, "
                "CONSTRAINT uq_fiscal_document_number UNIQUE "
                "(connection_id, environment, cbte_tipo, pos_number, cbte_number))"
            )
            connection.exec_driver_sql("DROP TABLE fiscal_documents")
            connection.exec_driver_sql("ALTER TABLE fiscal_documents_legacy RENAME TO fiscal_documents")
        elif legacy_schema == "index":
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX fiscal_documents_number_key "
                "ON fiscal_documents (connection_id, environment, cbte_tipo, pos_number, cbte_number)"
            )
        elif legacy_schema == "already_current":
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_fiscal_document_active_number "
                "ON fiscal_documents (connection_id, environment, cbte_tipo, pos_number, cbte_number) "
                "WHERE status <> 'rejected'"
            )
        elif legacy_schema == "incorrect_partial_index":
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_fiscal_document_active_number "
                "ON fiscal_documents (connection_id, environment, cbte_tipo, pos_number, cbte_number) "
                "WHERE status = 'rejected'"
            )

        if legacy_schema == "incorrect_partial_index":
            with pytest.raises(RuntimeError, match="no excluye únicamente"):
                _upgrade(connection)
            return

        _upgrade(connection)
        indexes = sa.inspect(connection).get_indexes("fiscal_documents")
        active = next(index for index in indexes if index["name"] == "uq_fiscal_document_active_number")
        assert active["unique"]
        assert active["column_names"] == columns
        assert "rejected" in str(active["dialect_options"].get("sqlite_where", "")).lower()

        connection.exec_driver_sql(
            "INSERT INTO fiscal_documents "
            "(connection_id, environment, cbte_tipo, pos_number, cbte_number, status) "
            "VALUES (1, 'homologacion', 6, 1, 1, 'rejected'), "
            "(1, 'homologacion', 6, 1, 1, 'rejected')"
        )
        connection.exec_driver_sql(
            "INSERT INTO fiscal_documents "
            "(connection_id, environment, cbte_tipo, pos_number, cbte_number, status) "
            "VALUES (1, 'homologacion', 6, 1, 1, 'pending')"
        )
        with pytest.raises(sa.exc.IntegrityError):
            connection.exec_driver_sql(
                "INSERT INTO fiscal_documents "
                "(connection_id, environment, cbte_tipo, pos_number, cbte_number, status) "
                "VALUES (1, 'homologacion', 6, 1, 1, 'authorized')"
            )
    engine.dispose()


def test_tenant_migration_stops_without_rewriting_inconsistent_rows():
    path = Path(__file__).parents[2] / "migrations" / "versions" / "20261204_01_fiscal_tenant_fk.py"
    spec = importlib.util.spec_from_file_location("fiscal_tenant_fk_migration", path)
    tenant_migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tenant_migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE fiscal_connections (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL)")
        connection.exec_driver_sql("CREATE TABLE branches (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL)")
        for table in ("fiscal_credentials", "fiscal_auth_tickets", "fiscal_points_of_sale", "fiscal_documents", "fiscal_document_events"):
            connection.exec_driver_sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, connection_id INTEGER NOT NULL, company_id INTEGER NOT NULL, branch_id INTEGER, fiscal_document_id INTEGER)")
        connection.exec_driver_sql("INSERT INTO fiscal_connections VALUES (1, 2)")
        connection.exec_driver_sql("INSERT INTO fiscal_credentials (id, connection_id, company_id) VALUES (1, 1, 1)")
        with pytest.raises(RuntimeError, match="relaciones de empresa inconsistentes"):
            with Operations.context(MigrationContext.configure(connection)):
                tenant_migration.upgrade()
        assert connection.exec_driver_sql("SELECT company_id, connection_id FROM fiscal_credentials WHERE id=1").one() == (1, 1)
    engine.dispose()
