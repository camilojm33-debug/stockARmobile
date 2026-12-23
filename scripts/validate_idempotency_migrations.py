"""Validate the two new idempotency migrations on an isolated PostgreSQL schema.

This script deliberately executes only the additive offline-client and purchase
request migrations. It does not run, import, stamp, or modify fiscal migrations.
The disposable schema is removed in a finally block.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import uuid

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text


ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "migrations" / "versions"


def _load_migration(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"No se pudo cargar la migración {path.name}.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    if os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
        raise SystemExit(
            "This validation is restricted to an isolated GitHub Actions PostgreSQL service."
        )

    database_url = (os.environ.get("DATABASE_URL") or "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL is required for PostgreSQL migration validation.")

    engine = create_engine(database_url, pool_pre_ping=True)
    schema_name = f"stockarmobile_idempotency_{uuid.uuid4().hex}"
    first_path = MIGRATIONS / "20261220_01_offline_client_creation.py"
    second_path = MIGRATIONS / "20261220_02_purchase_creation_request.py"

    try:
        with engine.connect() as connection:
            if connection.dialect.name != "postgresql":
                raise RuntimeError("La validación requiere PostgreSQL real.")
            connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
            connection.commit()
            connection.execute(text(f'SET search_path TO "{schema_name}"'))
            connection.commit()

            try:
                first = _load_migration(first_path, "offline_client_creation_migration")
                second = _load_migration(second_path, "purchase_creation_request_migration")
                if second.down_revision != first.revision:
                    raise AssertionError("La cadena de revisiones de idempotencia no es continua.")

                with connection.begin():
                    with Operations.context(MigrationContext.configure(connection)):
                        first.upgrade()
                        second.upgrade()
                        # Re-running both functions proves that their table-exists
                        # guards make the additive migrations safe to retry.
                        first.upgrade()
                        second.upgrade()

                    inspector = inspect(connection)
                    expected = {
                        "offline_client_creations": {
                            "id", "company_id", "user_id", "branch_id",
                            "request_key", "payload_hash", "response_location",
                        },
                        "purchase_creation_requests": {
                            "id", "company_id", "user_id", "branch_id",
                            "request_key", "payload_hash", "purchase_id",
                            "purchase_date", "response_location",
                        },
                    }
                    for table_name, required_columns in expected.items():
                        if not inspector.has_table(table_name):
                            raise AssertionError(f"No se creó {table_name}.")
                        present = {
                            column["name"]
                            for column in inspector.get_columns(table_name)
                        }
                        missing = required_columns - present
                        if missing:
                            raise AssertionError(
                                f"{table_name} no contiene columnas: {sorted(missing)}"
                            )

                    unique_constraints = {
                        name: {
                            tuple(item.get("column_names") or [])
                            for item in inspector.get_unique_constraints(name)
                        }
                        for name in expected
                    }
                    if ("company_id", "request_key") not in unique_constraints[
                        "offline_client_creations"
                    ]:
                        raise AssertionError(
                            "offline_client_creations no tiene clave única por empresa/solicitud."
                        )
                    if ("request_key",) not in unique_constraints[
                        "purchase_creation_requests"
                    ]:
                        raise AssertionError(
                            "purchase_creation_requests no tiene clave única por solicitud."
                        )

            finally:
                if connection.in_transaction():
                    connection.rollback()
                connection.execute(text("RESET search_path"))
                connection.commit()
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
                connection.commit()

        print("Idempotency migrations verified on isolated PostgreSQL schema.")

    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
