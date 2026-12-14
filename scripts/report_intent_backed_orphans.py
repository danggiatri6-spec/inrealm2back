"""Generate a read-only, digest-lock-aware report for intent-backed orphan blobs."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.database import SessionLocal
from backend.app.services.blob_collector import report_intent_backed_orphans


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--grace-days",
        type=float,
        default=7.0,
        help="Require all intents for a digest to be older than this window (default: 7 days).",
    )
    parser.add_argument("--limit", type=int, default=100, help="Maximum digest candidates to inspect (1-1000).")
    parser.add_argument("--after-digest", help="Resume after this lowercase SHA-256 digest (exclusive).")
    parser.add_argument("--output", type=Path, help="Optional JSON output path.")
    args = parser.parse_args()
    if args.grace_days < 1:
        parser.error("--grace-days must be at least 1 day")
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")
    if args.after_digest is not None and (len(args.after_digest) != 64 or any(c not in "0123456789abcdef" for c in args.after_digest)):
        parser.error("--after-digest must be a lowercase 64-character SHA-256 digest")

    with SessionLocal() as db:
        entries = report_intent_backed_orphans(
            db,
            grace_period=timedelta(days=args.grace_days),
            max_candidates=args.limit,
            after_digest=args.after_digest,
        )
    report = {
        "grace_days": args.grace_days,
        "scan_limit": args.limit,
        "deletion_performed": False,
        "candidate_count": sum(item["status"] == "orphan_candidate" for item in entries),
        "next_after_digest": entries[-1]["sha256"] if len(entries) == args.limit else None,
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
