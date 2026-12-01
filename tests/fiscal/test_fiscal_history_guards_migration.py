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
    / "20261203_01_fiscal_history_guards.py"
)
spec = importlib.util.spec_from_file_location("fiscal_history_guards_migration", MIGRATION_PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_fiscal_attempt_identity_and_events_are_append_only_on_sqlite():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE fiscal_documents (
                id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL,
                connection_id INTEGER NOT NULL, branch_id INTEGER,
                source_type TEXT NOT NULL, source_id INTEGER NOT NULL,
                idempotency_key TEXT NOT NULL, issuer_cuit TEXT NOT NULL,
                environment TEXT NOT NULL, cbte_tipo INTEGER NOT NULL,
                pos_number INTEGER NOT NULL, cbte_number INTEGER NOT NULL,
                status TEXT NOT NULL, receiver_doc_type INTEGER,
                receiver_doc_number TEXT, currency_code TEXT,
                exchange_rate NUMERIC, total_amount NUMERIC,
                cae TEXT, cae_due_date TEXT, result_code TEXT,
                observations_json TEXT, request_payload_json TEXT,
                request_fingerprint TEXT, response_summary_json TEXT,
                issued_at TEXT, authorized_at TEXT, created_at TEXT, updated_at TEXT
            )
        """)
        connection.exec_driver_sql("""
            CREATE TABLE fiscal_document_events (
                id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL,
                connection_id INTEGER NOT NULL, fiscal_document_id INTEGER,
                event_type TEXT NOT NULL, summary TEXT NOT NULL,
                details_json TEXT, request_id TEXT, created_at TEXT
            )
        """)
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

        connection.exec_driver_sql("""
            INSERT INTO fiscal_documents
            (id, company_id, connection_id, source_type, source_id, idempotency_key,
             issuer_cuit, environment, cbte_tipo, pos_number, cbte_number, status,
             currency_code, exchange_rate, total_amount, request_payload_json,
             request_fingerprint, issued_at)
            VALUES (1, 1, 1, 'sale', 1, 'key', '20123456786', 'homologacion',
                    6, 1, 1, 'pending', 'PES', 1, 121, '{\"original\":true}', 'hash', '2026-12-01')
        """)
        with pytest.raises(sa.exc.IntegrityError, match="immutable"):
            connection.exec_driver_sql("UPDATE fiscal_documents SET id=2 WHERE id=1")
        connection.exec_driver_sql("UPDATE fiscal_documents SET status='unknown' WHERE id=1")
        with pytest.raises(sa.exc.IntegrityError, match="immutable"):
            connection.exec_driver_sql("UPDATE fiscal_documents SET request_payload_json='{}' WHERE id=1")
        connection.exec_driver_sql(
            "UPDATE fiscal_documents SET status='rejected', result_code='R' WHERE id=1"
        )
        with pytest.raises(sa.exc.IntegrityError, match="immutable"):
            connection.exec_driver_sql("UPDATE fiscal_documents SET response_summary_json='{}' WHERE id=1")
        with pytest.raises(sa.exc.IntegrityError, match="retained"):
            connection.exec_driver_sql("DELETE FROM fiscal_documents WHERE id=1")

        connection.exec_driver_sql(
            "INSERT INTO fiscal_document_events "
            "(id, company_id, connection_id, event_type, summary) "
            "VALUES (1, 1, 1, 'authorization_started', 'Started')"
        )
        with pytest.raises(sa.exc.IntegrityError, match="append-only"):
            connection.exec_driver_sql("UPDATE fiscal_document_events SET summary='Changed' WHERE id=1")
        with pytest.raises(sa.exc.IntegrityError, match="append-only"):
            connection.exec_driver_sql("DELETE FROM fiscal_document_events WHERE id=1")
    engine.dispose()
