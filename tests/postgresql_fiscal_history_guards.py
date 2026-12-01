"""PostgreSQL-only verification of fiscal history immutability triggers.

Run explicitly against a disposable local database whose name contains 'test'.
"""
import importlib.util
import os
from pathlib import Path
import uuid

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy.engine import make_url


MIGRATION_PATH = (
    Path(__file__).parents[1]
    / "migrations"
    / "versions"
    / "20261203_01_fiscal_history_guards.py"
)
spec = importlib.util.spec_from_file_location("fiscal_history_guards_migration", MIGRATION_PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def _assert_statement_rejected(connection, statement):
    with pytest.raises(sa.exc.DBAPIError):
        with connection.begin_nested():
            connection.exec_driver_sql(statement)


def test_postgresql_fiscal_attempts_and_events_are_immutable():
    database_url = os.environ.get("DATABASE_URL", "")
    parsed = make_url(database_url)
    if (
        parsed.get_backend_name() not in {"postgresql", "postgres"}
        or (parsed.host or "").lower() not in {"localhost", "127.0.0.1", "::1"}
        or "test" not in (parsed.database or "").lower()
    ):
        pytest.fail("DATABASE_URL debe apuntar a una base PostgreSQL local desechable con 'test' en el nombre.")

    engine = sa.create_engine(database_url)
    schema = f"fiscal_guard_test_{uuid.uuid4().hex}"
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')

        with engine.connect() as connection:
            connection.exec_driver_sql(f'SET search_path TO "{schema}"')
            connection.commit()
            with connection.begin():
                connection.exec_driver_sql("""
                    CREATE TABLE fiscal_documents (
                        id INTEGER PRIMARY KEY,
                        company_id INTEGER NOT NULL,
                        connection_id INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        request_payload_json TEXT,
                        response_summary_json TEXT,
                        cae TEXT,
                        cae_due_date DATE,
                        result_code TEXT,
                        observations_json TEXT,
                        authorized_at TIMESTAMP,
                        updated_at TIMESTAMP
                    )
                """)
                connection.exec_driver_sql("""
                    CREATE TABLE fiscal_document_events (
                        id INTEGER PRIMARY KEY,
                        event_type TEXT NOT NULL,
                        summary TEXT NOT NULL
                    )
                """)
                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()

                connection.exec_driver_sql("""
                    INSERT INTO fiscal_documents
                    (id, company_id, connection_id, status, request_payload_json)
                    VALUES (1, 10, 20, 'pending', '{"original":true}')
                """)
                connection.exec_driver_sql(
                    "UPDATE fiscal_documents SET status='unknown' WHERE id=1"
                )
                _assert_statement_rejected(
                    connection,
                    "UPDATE fiscal_documents SET request_payload_json='{}' WHERE id=1",
                )
                connection.exec_driver_sql("""
                    UPDATE fiscal_documents
                    SET status='rejected', result_code='R', response_summary_json='{"result":"R"}'
                    WHERE id=1
                """)
                _assert_statement_rejected(
                    connection,
                    "UPDATE fiscal_documents SET response_summary_json='{}' WHERE id=1",
                )
                _assert_statement_rejected(
                    connection,
                    "DELETE FROM fiscal_documents WHERE id=1",
                )

                connection.exec_driver_sql(
                    "INSERT INTO fiscal_document_events (id, event_type, summary) "
                    "VALUES (1, 'authorization_started', 'Started')"
                )
                _assert_statement_rejected(
                    connection,
                    "UPDATE fiscal_document_events SET summary='Changed' WHERE id=1",
                )
                _assert_statement_rejected(
                    connection,
                    "DELETE FROM fiscal_document_events WHERE id=1",
                )
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        engine.dispose()
