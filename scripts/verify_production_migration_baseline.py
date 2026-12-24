"""Fail closed unless production is at the exact pre-idempotency Alembic head.

The next two revisions are additive and descend from this revision. This guard
prevents a normal startup from traversing an unexpected/older migration path,
including protected fiscal migration revisions, without first verifying the
commercial database's current Alembic version.
"""

from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, inspect, text

EXPECTED_PRODUCTION_BASELINE = "20261215_04_fiscal_preflight"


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
    if revisions != [EXPECTED_PRODUCTION_BASELINE]:
        current = ", ".join(revisions) if revisions else "(sin revisión)"
        raise RuntimeError(
            "La base comercial no está exactamente en la revisión esperada "
            f"{EXPECTED_PRODUCTION_BASELINE}; revisión detectada: {current}. "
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
