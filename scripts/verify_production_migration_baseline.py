"""Fail closed unless production is at a verified revision on the approved Alembic lineage.

Production starts from the fiscal preflight baseline and advances only through
explicitly reviewed additive revisions. A normal restart must accept already
deployed revisions as well as the initial baseline; otherwise the guard would
block every deployment after the first migration.
"""

from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, inspect, text

EXPECTED_PRODUCTION_BASELINE = "20261215_04_fiscal_preflight"
APPROVED_PRODUCTION_REVISIONS = frozenset({
    EXPECTED_PRODUCTION_BASELINE,
    "20261220_01_offline_client",
    "20261220_02_purchase_creation",
    "20261224_01_arca_business_plan",
})


def verify_baseline(connection) -> str:
    if not inspect(connection).has_table("alembic_version"):
        raise RuntimeError(
            "No existe alembic_version; se bloquea el arranque para no ejecutar "
            "una cadena de migraciones no verificada."
        )

    revisions = [
        str(value).strip()
        for value in connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalars()
        if str(value).strip()
    ]
    if len(revisions) != 1 or revisions[0] not in APPROVED_PRODUCTION_REVISIONS:
        current = ", ".join(revisions) if revisions else "(sin revisión)"
        approved = ", ".join(sorted(APPROVED_PRODUCTION_REVISIONS))
        raise RuntimeError(
            "La base comercial no está en una revisión aprobada de la cadena "
            f"de producción; revisión detectada: {current}. "
            f"Revisiones aprobadas: {approved}. "
            "No se ejecutaron migraciones. Requiere verificación manual."
        )
    return revisions[0]


def main() -> int:
    database_url = (os.getenv("DATABASE_URL") or "").strip()
    if not database_url:
        print("BLOCKED: DATABASE_URL no está configurada.", file=sys.stderr)
        return 2

    if database_url.startswith("postgres://"):
        database_url = "postgresql://" + database_url[len("postgres://"):]

    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            revision = verify_baseline(connection)
    except Exception as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 3
    finally:
        engine.dispose()

    print(f"Production migration baseline verified: {revision}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
