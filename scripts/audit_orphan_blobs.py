"""Generate a read-only report of old unreferenced asset blobs.

This command never deletes objects. Review the report and retain a safety window
before any separately approved cleanup operation.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from backend.app import storage
from backend.app.config import S3_BUCKET, S3_PREFIX, STORAGE_BACKEND, STORAGE_DIR
from backend.app.database import SessionLocal
from backend.app.models import Asset, RevisionAsset
from backend.app.services.blob_audit import find_orphan_candidates


def _storage_objects():
    if STORAGE_BACKEND == "s3":
        client = storage._get_s3_client()
        paginator = client.get_paginator("list_objects_v2")
        prefix = f"{S3_PREFIX}/" if S3_PREFIX else ""
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
            for item in page.get("Contents", []):
                yield {
                    "key": item["Key"],
                    "size": item["Size"],
                    "last_modified": item["LastModified"],
                }
        return

    if not STORAGE_DIR.exists():
        return
    for path in STORAGE_DIR.rglob("*"):
        if path.is_file():
            stat = path.stat()
            yield {
                "key": path.relative_to(STORAGE_DIR).as_posix(),
                "size": stat.st_size,
                "last_modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc),
            }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=24.0,
        help="Only report objects older than this safety window (default: 24 hours).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional JSON report path; defaults to stdout.",
    )
    args = parser.parse_args()
    if args.min_age_hours < 1:
        parser.error("--min-age-hours must be at least 1 hour")

    # A DB failure aborts the audit. Never interpret an unavailable database as
    # an empty reference set, which would make every stored blob look orphaned.
    with SessionLocal() as db:
        asset_digests = set(db.scalars(select(Asset.sha256).distinct()).all())
        revision_digests = set(db.scalars(select(RevisionAsset.sha256).distinct()).all())
    referenced = asset_digests | revision_digests

    cutoff = datetime.now(timezone.utc) - timedelta(hours=args.min_age_hours)
    candidates, unrecognized = find_orphan_candidates(
        _storage_objects(),
        referenced,
        older_than=cutoff,
        prefix=S3_PREFIX if STORAGE_BACKEND == "s3" else "",
    )
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "storage_backend": STORAGE_BACKEND,
        "min_age_hours": args.min_age_hours,
        "referenced_digest_count": len(referenced),
        "orphan_candidate_count": len(candidates),
        "unrecognized_object_count": unrecognized,
        "deletion_performed": False,
        "candidates": candidates,
    }
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
