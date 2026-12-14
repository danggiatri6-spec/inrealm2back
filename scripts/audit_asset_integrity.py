"""Read-only integrity verification for referenced content-addressed blobs.

The report contains digest identifiers and aggregate classifications only. This
command never writes to the database or mutates object storage.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from backend.app import storage
from backend.app.config import STORAGE_BACKEND
from backend.app.database import SessionLocal
from backend.app.models import Asset, RevisionAsset
from backend.app.services.blob_audit import verify_referenced_blobs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offset", type=int, default=0, help="Skip this many sorted digests.")
    parser.add_argument("--limit", type=int, default=1000, help="Maximum distinct digests to check (1-10000).")
    args = parser.parse_args()
    if args.offset < 0:
        parser.error("--offset must be zero or greater")
    if not 1 <= args.limit <= 10000:
        parser.error("--limit must be between 1 and 10000")

    # A database failure aborts the audit. Never interpret an unavailable
    # reference database as an empty set of assets.
    with SessionLocal() as db:
        asset_digests = set(db.scalars(select(Asset.sha256).distinct()).all())
        revision_digests = set(db.scalars(select(RevisionAsset.sha256).distinct()).all())

    referenced = sorted(asset_digests | revision_digests)
    selected = referenced[args.offset : args.offset + args.limit]
    report = verify_referenced_blobs(selected, storage.get_bytes)
    report.update({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "storage_backend": STORAGE_BACKEND,
        "reference_digest_count": len(referenced),
        "offset": args.offset,
        "limit": args.limit,
        "has_more": args.offset + len(selected) < len(referenced),
        "read_only": True,
        "deletion_performed": False,
    })
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
