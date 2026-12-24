"""Create or verify the independent critical-operation journal schema.

Requires CRITICAL_JOURNAL_DATABASE_URL. It intentionally does not fall back to
DATABASE_URL or execute migrations in the commercial database.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.critical_operation_journal_store import (
    CriticalJournalUnavailable,
    CriticalOperationJournalStore,
)


def main() -> int:
    configured = (os.getenv("CRITICAL_JOURNAL_DATABASE_URL") or "").strip()
    if not configured:
        print(
            "BLOCKED: configure CRITICAL_JOURNAL_DATABASE_URL.",
            file=sys.stderr,
        )
        return 2
    try:
        commercial_url = (os.getenv("DATABASE_URL") or "").strip()
        if not commercial_url:
            print("BLOCKED: configure DATABASE_URL to verify journal isolation.", file=sys.stderr)
            return 2
        store = CriticalOperationJournalStore(app_database_url=commercial_url)
        store.require_available(require_independent=True)
        store.ensure_schema()
        store.verify_schema()
    except CriticalJournalUnavailable as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 3
    print("Critical journal schema verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
