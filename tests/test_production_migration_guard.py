"""Fail-closed production Alembic baseline guard tests."""

import pytest
from sqlalchemy import create_engine, text

from scripts.verify_production_migration_baseline import (
    EXPECTED_PRODUCTION_BASELINE,
    verify_baseline,
)


def _engine_with_revisions(*revisions):
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"
        ))
        for revision in revisions:
            connection.execute(
                text("INSERT INTO alembic_version(version_num) VALUES (:revision)"),
                {"revision": revision},
            )
    return engine


def test_production_baseline_guard_accepts_exact_expected_revision():
    engine = _engine_with_revisions(EXPECTED_PRODUCTION_BASELINE)
    try:
        with engine.connect() as connection:
            assert verify_baseline(connection) == EXPECTED_PRODUCTION_BASELINE
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "revisions",
    [
        (),
        ("20261215_03_fiscal_authfix",),
        ("unexpected_revision",),
        (EXPECTED_PRODUCTION_BASELINE, "unexpected_second_head"),
    ],
)
def test_production_baseline_guard_rejects_unverified_migration_state(revisions):
    engine = _engine_with_revisions(*revisions)
    try:
        with engine.connect() as connection:
            with pytest.raises(RuntimeError, match="No se ejecutaron migraciones|no está exactamente"):
                verify_baseline(connection)
    finally:
        engine.dispose()


def test_production_baseline_guard_rejects_missing_alembic_version_table():
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.connect() as connection:
            with pytest.raises(RuntimeError, match="No existe alembic_version"):
                verify_baseline(connection)
    finally:
        engine.dispose()
