"""Fail-closed production Alembic revision guard tests."""

import pytest
from sqlalchemy import create_engine, text

from scripts.verify_production_migration_baseline import (
    APPROVED_PRODUCTION_REVISIONS,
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


@pytest.mark.parametrize("revision", sorted(APPROVED_PRODUCTION_REVISIONS))
def test_production_guard_accepts_each_verified_revision_on_approved_lineage(revision):
    engine = _engine_with_revisions(revision)
    try:
        with engine.connect() as connection:
            assert verify_baseline(connection) == revision
    finally:
        engine.dispose()


def test_expected_production_baseline_is_the_fiscal_preflight_revision():
    assert EXPECTED_PRODUCTION_BASELINE == "20261215_04_fiscal_preflight"


@pytest.mark.parametrize(
    "revisions",
    [
        (),
        ("20261215_03_fiscal_authfix",),
        ("unexpected_revision",),
        (EXPECTED_PRODUCTION_BASELINE, "unexpected_second_head"),
        ("20261220_02_purchase_creation", "20261224_01_arca_business_plan"),
    ],
)
def test_production_guard_rejects_unverified_or_multi_head_migration_state(revisions):
    engine = _engine_with_revisions(*revisions)
    try:
        with engine.connect() as connection:
            with pytest.raises(RuntimeError, match="No se ejecutaron migraciones|no está en una revisión aprobada"):
                verify_baseline(connection)
    finally:
        engine.dispose()


def test_production_guard_rejects_missing_alembic_version_table():
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.connect() as connection:
            with pytest.raises(RuntimeError, match="No existe alembic_version"):
                verify_baseline(connection)
    finally:
        engine.dispose()
