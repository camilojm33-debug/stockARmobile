"""Regression tests for the independent critical-operation journal."""

import json
import os
import uuid

import pytest

from services.critical_operation_journal_store import (
    CriticalJournalUnavailable,
    CriticalOperationJournalStore,
)


def test_journal_requires_configuration_and_independent_endpoint(monkeypatch):
    monkeypatch.delenv("CRITICAL_JOURNAL_DATABASE_URL", raising=False)
    store = CriticalOperationJournalStore(app_database_url=None)
    with pytest.raises(CriticalJournalUnavailable, match="no disponible"):
        store.require_available()

    monkeypatch.setenv(
        "CRITICAL_JOURNAL_DATABASE_URL",
        "postgresql+psycopg://journal:test@postgres.internal:5432/journal",
    )
    same_service = CriticalOperationJournalStore(
        app_database_url="postgresql+psycopg://app:test@postgres.internal:5432/commercial",
    )
    try:
        assert same_service.is_independent is False
        with pytest.raises(CriticalJournalUnavailable, match="independiente"):
            same_service.require_available(require_independent=True)
    finally:
        if same_service._engine is not None:
            same_service._engine.dispose()


def test_journal_normalizes_postgres_url_aliases_before_endpoint_comparison():
    assert CriticalOperationJournalStore._is_independent_endpoint(
        "postgresql+psycopg://journal:test@same-db.internal:5432/journal",
        "postgres://app:test@same-db.internal:5432/commercial",
    ) is False
    assert CriticalOperationJournalStore._is_independent_endpoint(
        "postgres://journal:test@journal-db.internal:5432/journal",
        "postgresql://app:test@commercial-db.internal:5432/commercial",
    ) is True


def test_journal_accepts_distinct_database_services(monkeypatch):
    monkeypatch.setenv(
        "CRITICAL_JOURNAL_DATABASE_URL",
        "postgresql+psycopg://journal:test@journal.internal:5432/journal",
    )
    store = CriticalOperationJournalStore(
        app_database_url="postgresql+psycopg://app:test@commercial.internal:5432/commercial",
    )
    try:
        assert store.is_independent is True
    finally:
        if store._engine is not None:
            store._engine.dispose()


def test_independent_journal_schema_and_lifecycle_postgresql():
    journal_url = (os.getenv("CRITICAL_JOURNAL_DATABASE_URL") or "").strip()
    commercial_url = (os.getenv("DATABASE_URL") or "").strip()
    if not journal_url or not commercial_url:
        pytest.skip("requires independent PostgreSQL journal and commercial PostgreSQL")

    store = CriticalOperationJournalStore(app_database_url=commercial_url)
    operation_type = "ci_regression"
    request_key = f"ci-{uuid.uuid4().hex}"
    company_id = 900000000
    try:
        assert store.is_independent is True
        store.require_available(require_independent=True)
        store.ensure_schema()
        store.verify_schema()

        reserved = store.reserve(
            operation_type=operation_type,
            request_key=request_key,
            company_id=company_id,
            user_id=900000001,
            branch_id=900000002,
            payload_hash="a" * 64,
            external_reference="ci-regression-reference",
            state="processing",
            external_call_count=1,
            payload_json=json.dumps({"purpose": "ci-regression"}),
            audit_event="ci_reserved",
        )
        assert reserved["state"] == "processing"
        assert reserved["external_call_count"] == 1

        current = store.get(
            operation_type=operation_type,
            request_key=request_key,
            company_id=company_id,
        )
        assert current is not None
        assert current["payload_hash"] == "a" * 64

        updated = store.update(
            operation_type=operation_type,
            request_key=request_key,
            company_id=company_id,
            state="confirmed",
            external_id="ci-external-id",
            external_created=True,
            audit_event="ci_confirmed",
        )
        assert updated["state"] == "confirmed"
        assert updated["external_created"] is True
        assert updated["external_id"] == "ci-external-id"
        events = json.loads(updated["audit_json"])
        assert [event["event"] for event in events] == ["ci_reserved", "ci_confirmed"]

        rows = store.rows_for_company(company_id)
        assert any(
            row["operation_type"] == operation_type and row["request_key"] == request_key
            for row in rows
        )
        store.verify_schema()
    finally:
        try:
            store.clear_company(company_id)
        finally:
            if store._engine is not None:
                store._engine.dispose()
