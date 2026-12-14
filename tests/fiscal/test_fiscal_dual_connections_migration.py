import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext


def test_sqlite_dual_profile_migration_recreates_tenant_triggers():
    project_root = Path(__file__).resolve().parents[2]
    migration_path = project_root / "migrations" / "versions" / "20261209_01_fiscal_dual_connections.py"
    spec = importlib.util.spec_from_file_location("fiscal_dual_connections_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE fiscal_connections ("
            "id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, "
            "mode TEXT NOT NULL, environment TEXT NOT NULL, "
            "CONSTRAINT uq_fiscal_connections_company UNIQUE (company_id))"
        )
        for table in (
            "fiscal_credentials",
            "fiscal_auth_tickets",
            "fiscal_points_of_sale",
            "fiscal_document_events",
        ):
            connection.exec_driver_sql(
                f"CREATE TABLE {table} ("
                "id INTEGER PRIMARY KEY, connection_id INTEGER, company_id INTEGER)"
            )
        connection.exec_driver_sql(
            "CREATE TABLE fiscal_documents ("
            "id INTEGER PRIMARY KEY, connection_id INTEGER, company_id INTEGER, "
            "issuer_cuit TEXT, environment TEXT, cbte_tipo INTEGER, "
            "pos_number INTEGER, cbte_number INTEGER, status TEXT)"
        )

        connection.exec_driver_sql(
            "INSERT INTO fiscal_connections "
            "(id, company_id, mode, environment) VALUES (1, 10, 'own', 'homologacion')"
        )
        for operation_table in (
            "fiscal_credentials",
            "fiscal_auth_tickets",
            "fiscal_points_of_sale",
            "fiscal_documents",
            "fiscal_document_events",
        ):
            name = {
                "fiscal_credentials": "fk_fiscal_credential_tenant",
                "fiscal_auth_tickets": "fk_fiscal_ticket_tenant",
                "fiscal_points_of_sale": "fk_fiscal_pos_tenant",
                "fiscal_documents": "fk_fiscal_document_tenant",
                "fiscal_document_events": "fk_fiscal_event_tenant",
            }[operation_table]
            connection.exec_driver_sql(
                f"CREATE TRIGGER {name}_insert BEFORE INSERT ON {operation_table} "
                "WHEN NEW.connection_id IS NOT NULL BEGIN "
                "SELECT RAISE(ABORT, 'Fiscal tenant relationship mismatch'); END"
            )

        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

        columns = {item["name"] for item in sa.inspect(connection).get_columns("fiscal_connections")}
        assert "is_selected" in columns
        for name in (
            "fk_fiscal_credential_tenant",
            "fk_fiscal_ticket_tenant",
            "fk_fiscal_pos_tenant",
            "fk_fiscal_document_tenant",
            "fk_fiscal_event_tenant",
        ):
            assert sa.inspect(connection).has_table("fiscal_connections")
            trigger_names = {
                row[0]
                for row in connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                )
            }
            assert f"{name}_insert" in trigger_names
            assert f"{name}_update" in trigger_names
    engine.dispose()
