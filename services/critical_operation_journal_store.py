"""Independent durable journal for operations that can affect external systems."""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine, make_url


class CriticalJournalUnavailable(RuntimeError):
    pass


class CriticalOperationJournalStore:
    @staticmethod
    def _endpoint_identity(database_url: str | None) -> tuple[str, str, int | str] | None:
        if not database_url:
            return None
        try:
            parsed = make_url(database_url)
            backend = parsed.get_backend_name()
            # SQLAlchemy/Render may expose PostgreSQL URLs as either postgres://
            # or postgresql://. They refer to the same backend and must never be
            # treated as different endpoints for the production independence check.
            if backend == "postgres":
                backend = "postgresql"
            if backend == "sqlite":
                return (backend, "", parsed.database or "")
            if not parsed.host:
                return None
            default_port = {"postgresql": 5432, "mysql": 3306, "mariadb": 3306}.get(backend)
            return (backend, parsed.host.lower(), parsed.port or default_port or 0)
        except Exception:
            return None

    @classmethod
    def _is_independent_endpoint(cls, journal_url: str | None, app_url: str | None) -> bool:
        journal_endpoint = cls._endpoint_identity(journal_url)
        app_endpoint = cls._endpoint_identity(app_url)
        # Production requires a distinct database service endpoint, not merely
        # another database/schema on the same PostgreSQL server.
        return journal_endpoint is not None and app_endpoint is not None and journal_endpoint != app_endpoint

    def __init__(self, app_database_url: str | None = None, fallback_db: Any | None = None) -> None:
        configured = (os.getenv("CRITICAL_JOURNAL_DATABASE_URL") or "").strip()
        self._independent = self._is_independent_endpoint(configured, app_database_url)
        self._fallback_db = fallback_db if not configured else None
        url = configured or app_database_url
        if url and url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        self._engine: Engine | None = None if self._fallback_db is not None else (
            create_engine(url, pool_pre_ping=True, pool_recycle=300) if url else None
        )

    def _uses_fallback(self) -> bool:
        return self._fallback_db is not None

    @staticmethod
    def _normalize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        normalized = dict(row)
        if "external_created" in normalized:
            normalized["external_created"] = bool(normalized["external_created"])
        return normalized

    @property
    def is_independent(self) -> bool:
        return self._independent

    @property
    def uses_fallback(self) -> bool:
        return self._uses_fallback()

    def require_available(self, *, require_independent: bool = False) -> None:
        if require_independent and not self._independent:
            raise CriticalJournalUnavailable(
                "El journal crítico debe usar un servicio de base de datos independiente del comercial."
            )
        if self._uses_fallback():
            self._fallback_db.session.execute(text("SELECT 1"))
            return
        if self._engine is None:
            raise CriticalJournalUnavailable(
                "Journal crítico no disponible. No se inició la operación."
            )
        with self._engine.connect() as connection:
            connection.execute(text("SELECT 1"))

    def ensure_schema(self) -> None:
        self.require_available()
        if self._uses_fallback():
            dialect_name = self._fallback_db.engine.dialect.name
            session = self._fallback_db.session
            if dialect_name == "sqlite":
                session.execute(text(
                        """
                        CREATE TABLE IF NOT EXISTS critical_operation_journal (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            operation_type VARCHAR(40) NOT NULL,
                            request_key VARCHAR(128) NOT NULL,
                            company_id INTEGER NOT NULL,
                            user_id INTEGER NOT NULL,
                            branch_id INTEGER NOT NULL,
                            payload_hash VARCHAR(64) NOT NULL,
                            external_reference VARCHAR(255),
                            external_id VARCHAR(120),
                            local_record_id INTEGER,
                            state VARCHAR(20) NOT NULL,
                            external_call_count INTEGER NOT NULL DEFAULT 0,
                            external_created BOOLEAN NOT NULL DEFAULT FALSE,
                            payload_json TEXT NOT NULL,
                            audit_json TEXT NOT NULL,
                            created_at TIMESTAMP NOT NULL,
                            updated_at TIMESTAMP NOT NULL,
                            UNIQUE (operation_type, request_key),
                            CHECK (state IN ('processing','uncertain','confirmed','blocked','restored'))
                        )
                        """
                ))
            else:
                session.execute(text(
                        """
                        CREATE TABLE IF NOT EXISTS critical_operation_journal (
                            id BIGSERIAL PRIMARY KEY,
                            operation_type VARCHAR(40) NOT NULL,
                            request_key VARCHAR(128) NOT NULL,
                            company_id INTEGER NOT NULL,
                            user_id INTEGER NOT NULL,
                            branch_id INTEGER NOT NULL,
                            payload_hash VARCHAR(64) NOT NULL,
                            external_reference VARCHAR(255),
                            external_id VARCHAR(120),
                            local_record_id INTEGER,
                            state VARCHAR(20) NOT NULL,
                            external_call_count INTEGER NOT NULL DEFAULT 0,
                            external_created BOOLEAN NOT NULL DEFAULT FALSE,
                            payload_json TEXT NOT NULL,
                            audit_json TEXT NOT NULL,
                            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
                            UNIQUE (operation_type, request_key)
                        )
                        """
                ))
            return
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    """
                    CREATE TABLE IF NOT EXISTS critical_operation_journal (
                        id BIGSERIAL PRIMARY KEY,
                        operation_type VARCHAR(40) NOT NULL,
                        request_key VARCHAR(128) NOT NULL,
                        company_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        branch_id INTEGER NOT NULL,
                        payload_hash VARCHAR(64) NOT NULL,
                        external_reference VARCHAR(255),
                        external_id VARCHAR(120),
                        local_record_id INTEGER,
                        state VARCHAR(20) NOT NULL,
                        external_call_count INTEGER NOT NULL DEFAULT 0,
                        external_created BOOLEAN NOT NULL DEFAULT FALSE,
                        payload_json TEXT NOT NULL,
                        audit_json TEXT NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        updated_at TIMESTAMP NOT NULL,
                        UNIQUE (operation_type, request_key),
                        CONSTRAINT ck_critical_operation_journal_state
                            CHECK (state IN ('processing','uncertain','confirmed','blocked','restored'))
                    )
                    """
                ))
            else:
                connection.execute(text(
                    """
                    CREATE TABLE IF NOT EXISTS critical_operation_journal (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        operation_type VARCHAR(40) NOT NULL,
                        request_key VARCHAR(128) NOT NULL,
                        company_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        branch_id INTEGER NOT NULL,
                        payload_hash VARCHAR(64) NOT NULL,
                        external_reference VARCHAR(255),
                        external_id VARCHAR(120),
                        local_record_id INTEGER,
                        state VARCHAR(20) NOT NULL,
                        external_call_count INTEGER NOT NULL DEFAULT 0,
                        external_created BOOLEAN NOT NULL DEFAULT FALSE,
                        payload_json TEXT NOT NULL,
                        audit_json TEXT NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        updated_at TIMESTAMP NOT NULL,
                        UNIQUE (operation_type, request_key),
                        CHECK (state IN ('processing','uncertain','confirmed','blocked','restored'))
                    )
                    """
                ))

    def verify_schema(self) -> None:
        """Fail closed when an existing journal table is incomplete or lacks its unique key."""
        self.require_available()
        engine = self._fallback_db.engine if self._uses_fallback() else self._engine
        if engine is None:
            raise CriticalJournalUnavailable("No hay conexión para verificar el journal crítico.")
        inspector = inspect(engine)
        table_name = "critical_operation_journal"
        if not inspector.has_table(table_name):
            raise CriticalJournalUnavailable("No existe la tabla del journal crítico.")
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        required_columns = {
            "id", "operation_type", "request_key", "company_id", "user_id",
            "branch_id", "payload_hash", "external_reference", "external_id",
            "local_record_id", "state", "external_call_count", "external_created",
            "payload_json", "audit_json", "created_at", "updated_at",
        }
        missing = sorted(required_columns - columns)
        if missing:
            raise CriticalJournalUnavailable(
                "El esquema del journal crítico está incompleto: " + ", ".join(missing)
            )
        unique_keys = {
            tuple(constraint.get("column_names") or [])
            for constraint in inspector.get_unique_constraints(table_name)
        }
        if ("operation_type", "request_key") not in unique_keys:
            raise CriticalJournalUnavailable(
                "El journal crítico no tiene la restricción única requerida."
            )

    def reserve(self, *, operation_type: str, request_key: str, company_id: int,
                user_id: int, branch_id: int, payload_hash: str,
                external_reference: str | None = None, external_id: str | None = None,
                local_record_id: int | None = None, state: str,
                external_call_count: int = 0, external_created: bool = False,
                payload_json: str, audit_event: str = "reserved") -> dict[str, Any]:
        self.require_available()
        if self._uses_fallback():
            self.ensure_schema()
        audit = [{
            "event": audit_event,
            "state": state,
            "occurred_at": datetime.utcnow().isoformat(),
        }]
        now = datetime.utcnow()
        params = {
            "operation_type": operation_type,
            "request_key": request_key,
            "company_id": company_id,
            "user_id": user_id,
            "branch_id": branch_id,
            "payload_hash": payload_hash,
            "external_reference": external_reference,
            "external_id": external_id,
            "local_record_id": local_record_id,
            "state": state,
            "external_call_count": external_call_count,
            "external_created": external_created,
            "payload_json": payload_json,
            "audit_json": json.dumps(audit, ensure_ascii=False),
            "created_at": now,
            "updated_at": now,
        }
        if self._uses_fallback():
            session = self._fallback_db.session
            existing = session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().first()
            if existing:
                return self._normalize_row(dict(existing))
            session.execute(text(
                """
                INSERT INTO critical_operation_journal (
                    operation_type, request_key, company_id, user_id, branch_id,
                    payload_hash, external_reference, external_id, local_record_id,
                    state, external_call_count, external_created, payload_json, audit_json,
                    created_at, updated_at
                ) VALUES (
                    :operation_type, :request_key, :company_id, :user_id, :branch_id,
                    :payload_hash, :external_reference, :external_id, :local_record_id,
                    :state, :external_call_count, :external_created, :payload_json, :audit_json,
                    :created_at, :updated_at
                )
                """
            ), params)
            row = session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().one()
            return self._normalize_row(dict(row))
        with self._engine.begin() as connection:
            existing = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().first()
            if existing:
                return self._normalize_row(dict(existing))
            connection.execute(text(
                """
                INSERT INTO critical_operation_journal (
                    operation_type, request_key, company_id, user_id, branch_id,
                    payload_hash, external_reference, external_id, local_record_id,
                    state, external_call_count, external_created, payload_json, audit_json,
                    created_at, updated_at
                ) VALUES (
                    :operation_type, :request_key, :company_id, :user_id, :branch_id,
                    :payload_hash, :external_reference, :external_id, :local_record_id,
                    :state, :external_call_count, :external_created, :payload_json, :audit_json,
                    :created_at, :updated_at
                )
                """
            ), params)
            row = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().one()
            return self._normalize_row(dict(row))

    def update(self, *, operation_type: str, request_key: str, company_id: int,
               audit_event: str | None = None, **changes: Any) -> dict[str, Any]:
        self.require_available()
        if self._uses_fallback():
            self.ensure_schema()
        allowed = {
            "state", "external_reference", "external_id", "local_record_id",
            "external_call_count", "external_created", "payload_json",
        }
        updates = {key: value for key, value in changes.items() if key in allowed}
        params = {
            "operation_type": operation_type,
            "request_key": request_key,
            "company_id": company_id,
        }
        if self._uses_fallback():
            session = self._fallback_db.session
            row = session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().first()
            if row is None:
                raise CriticalJournalUnavailable("El registro crítico no existe.")
            audit = []
            try:
                audit = json.loads(row["audit_json"] or "[]")
                if not isinstance(audit, list):
                    audit = []
            except (TypeError, json.JSONDecodeError):
                audit = []
            audit.append({
                "event": audit_event or "updated",
                "state": updates.get("state", row["state"]),
                "external_id": updates.get("external_id", row["external_id"]),
                "occurred_at": datetime.utcnow().isoformat(),
            })
            updates["audit_json"] = json.dumps(audit[-200:], ensure_ascii=False)
            updates["updated_at"] = datetime.utcnow()
            set_sql = ", ".join(f"{key}=:{key}" for key in updates)
            session.execute(text(
                f"UPDATE critical_operation_journal SET {set_sql} "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), {**params, **updates})
            result = session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().one()
            return self._normalize_row(dict(result))
        with self._engine.begin() as connection:
            row = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().first()
            if row is None:
                raise CriticalJournalUnavailable("El registro crítico no existe.")
            audit = []
            try:
                audit = json.loads(row["audit_json"] or "[]")
                if not isinstance(audit, list):
                    audit = []
            except (TypeError, json.JSONDecodeError):
                audit = []
            audit.append({
                "event": audit_event or "updated",
                "state": updates.get("state", row["state"]),
                "external_id": updates.get("external_id", row["external_id"]),
                "occurred_at": datetime.utcnow().isoformat(),
            })
            updates["audit_json"] = json.dumps(audit[-200:], ensure_ascii=False)
            updates["updated_at"] = datetime.utcnow()
            set_sql = ", ".join(f"{key}=:{key}" for key in updates)
            connection.execute(text(
                f"UPDATE critical_operation_journal SET {set_sql} "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), {**params, **updates})
            result = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), params).mappings().one()
            return self._normalize_row(dict(result))

    def get(self, *, operation_type: str, request_key: str, company_id: int) -> dict[str, Any] | None:
        self.require_available()
        if self._uses_fallback():
            self.ensure_schema()
        if self._uses_fallback():
            row = self._fallback_db.session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), {
                "operation_type": operation_type,
                "request_key": request_key,
                "company_id": company_id,
            }).mappings().first()
            return self._normalize_row(dict(row)) if row else None
        with self._engine.connect() as connection:
            row = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE operation_type=:operation_type AND request_key=:request_key "
                "AND company_id=:company_id"
            ), {
                "operation_type": operation_type,
                "request_key": request_key,
                "company_id": company_id,
            }).mappings().first()
            return self._normalize_row(dict(row)) if row else None

    def rows_for_company(self, company_id: int) -> list[dict[str, Any]]:
        self.require_available()
        if self._uses_fallback():
            self.ensure_schema()
        if self._uses_fallback():
            rows = self._fallback_db.session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE company_id=:company_id ORDER BY id ASC"
            ), {"company_id": company_id}).mappings().all()
            return [self._normalize_row(dict(row)) for row in rows]
        with self._engine.connect() as connection:
            rows = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE company_id=:company_id ORDER BY id ASC"
            ), {"company_id": company_id}).mappings().all()
            return [self._normalize_row(dict(row)) for row in rows]

    def clear_company(self, company_id: int) -> None:
        """Test-only cleanup hook. Independent production journals are never cleared."""
        self.require_available()
        if self._uses_fallback():
            self._fallback_db.session.execute(text(
                "DELETE FROM critical_operation_journal WHERE company_id=:company_id"
            ), {"company_id": int(company_id)})
            self._fallback_db.session.flush()
            return
        with self._engine.begin() as connection:
            connection.execute(text(
                "DELETE FROM critical_operation_journal WHERE company_id=:company_id"
            ), {"company_id": int(company_id)})

    def merge_restore_rows(self, *, company_id: int, rows: list[dict[str, Any]],
                           restored_by_user_id: int | None) -> None:
        """Preserve live rows and merge only absent rows, never reactivating."""
        self.require_available()
        if self._uses_fallback():
            self.ensure_schema()
        if self._uses_fallback():
            session = self._fallback_db.session
            live_rows = session.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE company_id=:company_id"
            ), {"company_id": int(company_id)}).mappings().all()
            live_keys = {
                (str(row["operation_type"]), str(row["request_key"]))
                for row in live_rows
            }
            for row in live_rows:
                audit = []
                try:
                    audit = json.loads(row["audit_json"] or "[]")
                    if not isinstance(audit, list):
                        audit = []
                except (TypeError, json.JSONDecodeError):
                    audit = []
                audit.append({
                    "event": "restore_preserved",
                    "company_id": int(company_id),
                    "restored_by_user_id": restored_by_user_id,
                    "state_before_restore": row["state"],
                    "occurred_at": datetime.utcnow().isoformat(),
                })
                session.execute(text(
                    "UPDATE critical_operation_journal SET audit_json=:audit_json, "
                    "updated_at=:updated_at WHERE id=:id"
                ), {
                    "id": row["id"],
                    "audit_json": json.dumps(audit[-200:], ensure_ascii=False),
                    "updated_at": datetime.utcnow(),
                })
            for source in rows:
                if not isinstance(source, dict):
                    continue
                operation_type = str(source.get("operation_type") or "").strip()
                request_key = str(source.get("request_key") or "").strip()
                if not operation_type or not request_key:
                    continue
                key = (operation_type, request_key)
                if key in live_keys:
                    continue
                if int(source.get("company_id") or 0) != int(company_id):
                    continue
                audit = []
                try:
                    audit = json.loads(source.get("audit_json") or "[]")
                    if not isinstance(audit, list):
                        audit = []
                except (TypeError, json.JSONDecodeError):
                    audit = []
                audit.append({
                    "event": "restored_from_backup_but_not_reactivated",
                    "company_id": int(company_id),
                    "restored_by_user_id": restored_by_user_id,
                    "occurred_at": datetime.utcnow().isoformat(),
                })
                now = datetime.utcnow()
                session.execute(text(
                    """
                    INSERT INTO critical_operation_journal (
                        operation_type, request_key, company_id, user_id, branch_id,
                        payload_hash, external_reference, external_id, local_record_id,
                        state, external_call_count, external_created, payload_json,
                        audit_json, created_at, updated_at
                    ) VALUES (
                        :operation_type, :request_key, :company_id, :user_id, :branch_id,
                        :payload_hash, :external_reference, :external_id, :local_record_id,
                        :state, :external_call_count, :external_created, :payload_json,
                        :audit_json, :created_at, :updated_at
                    )
                    """
                ), {
                    "operation_type": operation_type,
                    "request_key": request_key,
                    "company_id": int(company_id),
                    "user_id": int(source.get("user_id") or 0),
                    "branch_id": int(source.get("branch_id") or 0),
                    "payload_hash": str(source.get("payload_hash") or ""),
                    "external_reference": source.get("external_reference"),
                    "external_id": source.get("external_id"),
                    "local_record_id": source.get("local_record_id"),
                    "state": str(source.get("state") or "blocked"),
                    "external_call_count": int(source.get("external_call_count") or 0),
                    "external_created": bool(source.get("external_created")),
                    "payload_json": str(source.get("payload_json") or "{}"),
                    "audit_json": json.dumps(audit[-200:], ensure_ascii=False),
                    "created_at": now,
                    "updated_at": now,
                })
            return
        live_keys = {
            (str(row["operation_type"]), str(row["request_key"]))
            for row in self.rows_for_company(company_id)
        }
        with self._engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(:company_id)"
                ), {"company_id": int(company_id)})
            live_rows = connection.execute(text(
                "SELECT * FROM critical_operation_journal "
                "WHERE company_id=:company_id"
            ), {"company_id": int(company_id)}).mappings().all()
            live_keys = {
                (str(row["operation_type"]), str(row["request_key"]))
                for row in live_rows
            }
            for row in live_rows:
                audit = []
                try:
                    audit = json.loads(row["audit_json"] or "[]")
                    if not isinstance(audit, list):
                        audit = []
                except (TypeError, json.JSONDecodeError):
                    audit = []
                audit.append({
                    "event": "restore_preserved",
                    "company_id": int(company_id),
                    "restored_by_user_id": restored_by_user_id,
                    "state_before_restore": row["state"],
                    "occurred_at": datetime.utcnow().isoformat(),
                })
                connection.execute(text(
                    "UPDATE critical_operation_journal SET audit_json=:audit_json, "
                    "updated_at=:updated_at "
                    "WHERE id=:id"
                ), {
                    "id": row["id"],
                    "audit_json": json.dumps(audit[-200:], ensure_ascii=False),
                    "updated_at": datetime.utcnow(),
                })
            for source in rows:
                if not isinstance(source, dict):
                    continue
                operation_type = str(source.get("operation_type") or "").strip()
                request_key = str(source.get("request_key") or "").strip()
                if not operation_type or not request_key:
                    continue
                key = (operation_type, request_key)
                if key in live_keys:
                    continue
                if int(source.get("company_id") or 0) != int(company_id):
                    continue
                audit = []
                try:
                    audit = json.loads(source.get("audit_json") or "[]")
                    if not isinstance(audit, list):
                        audit = []
                except (TypeError, json.JSONDecodeError):
                    audit = []
                audit.append({
                    "event": "restored_from_backup_but_not_reactivated",
                    "company_id": int(company_id),
                    "restored_by_user_id": restored_by_user_id,
                    "occurred_at": datetime.utcnow().isoformat(),
                })
                now = datetime.utcnow()
                connection.execute(text(
                    """
                    INSERT INTO critical_operation_journal (
                        operation_type, request_key, company_id, user_id, branch_id,
                        payload_hash, external_reference, external_id, local_record_id,
                        state, external_call_count, external_created, payload_json,
                        audit_json, created_at, updated_at
                    ) VALUES (
                        :operation_type, :request_key, :company_id, :user_id, :branch_id,
                        :payload_hash, :external_reference, :external_id, :local_record_id,
                        :state, :external_call_count, :external_created, :payload_json,
                        :audit_json, :created_at, :updated_at
                    )
                    """
                ), {
                    "operation_type": operation_type,
                    "request_key": request_key,
                    "company_id": int(company_id),
                    "user_id": int(source.get("user_id") or 0),
                    "branch_id": int(source.get("branch_id") or 0),
                    "payload_hash": str(source.get("payload_hash") or ""),
                    "external_reference": source.get("external_reference"),
                    "external_id": source.get("external_id"),
                    "local_record_id": source.get("local_record_id"),
                    "state": str(source.get("state") or "blocked"),
                    "external_call_count": int(source.get("external_call_count") or 0),
                    "external_created": bool(source.get("external_created")),
                    "payload_json": str(source.get("payload_json") or "{}"),
                    "audit_json": json.dumps(audit[-200:], ensure_ascii=False),
                    "created_at": now,
                    "updated_at": now,
                })
