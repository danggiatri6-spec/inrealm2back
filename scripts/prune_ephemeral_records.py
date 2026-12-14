"""Run as a scheduled job: python scripts/prune_ephemeral_records.py."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.database import SessionLocal
from backend.app.maintenance import prune_expired_ephemeral_records


def main() -> None:
    with SessionLocal() as db:
        counts = prune_expired_ephemeral_records(db)
    print(
        "Pruned expired records: "
        f"preview_tickets={counts['preview_tickets_deleted']} "
        f"asset_grants={counts['asset_grants_deleted']}"
    )


if __name__ == "__main__":
    main()
