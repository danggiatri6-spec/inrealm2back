"""Emit a bounded, read-only report of stale BlobUploadIntent rows."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.database import SessionLocal
from backend.app.services.upload_intent_audit import report_stale_upload_intents


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stale-hours", type=float, default=24.0)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--after-id")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.stale_hours <= 0:
        parser.error("--stale-hours must be positive")
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")

    with SessionLocal() as db:
        entries = report_stale_upload_intents(
            db,
            stale_after=timedelta(hours=args.stale_hours),
            limit=args.limit,
            after_id=args.after_id,
        )
    report = {
        "stale_hours": args.stale_hours,
        "scan_limit": args.limit,
        "mutation_performed": False,
        "next_after_id": entries[-1]["intent_id"] if len(entries) == args.limit and "intent_id" in entries[-1] else None,
        "entries": entries,
    }
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
