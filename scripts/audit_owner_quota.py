"""Generate a read-only report of owner quota-ledger consistency."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from backend.app.database import SessionLocal
from backend.app.models import (
    Asset,
    OwnerAssetBlob,
    OwnerStorageUsage,
    RevisionAsset,
    Scene,
    SceneRevision,
)
from backend.app.services.quota_audit import build_quota_audit_report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional JSON report path; defaults to stdout.")
    args = parser.parse_args()

    # Query failure aborts the audit; an empty result must never be mistaken for
    # an empty ledger when the database is unavailable.
    with SessionLocal() as db:
        # All four ledger/reference queries must observe one database snapshot.
        # PostgreSQL READ COMMITTED could otherwise mix states across queries
        # while concurrent uploads or publishes are committing.
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        current_assets = [
            {"owner_id": owner, "sha256": digest, "size_bytes": size}
            for owner, digest, size in db.execute(
                select(Scene.owner_id, Asset.sha256, Asset.size_bytes)
                .join(Scene, Scene.id == Asset.scene_id)
            ).all()
        ]
        revision_assets = [
            {"owner_id": owner, "sha256": digest, "size_bytes": size}
            for owner, digest, size in db.execute(
                select(Scene.owner_id, RevisionAsset.sha256, RevisionAsset.size_bytes)
                .join(SceneRevision, SceneRevision.id == RevisionAsset.revision_id)
                .join(Scene, Scene.id == SceneRevision.scene_id)
            ).all()
        ]
        ledger_rows = [
            {"owner_id": owner, "sha256": digest, "size_bytes": size}
            for owner, digest, size in db.execute(
                select(OwnerAssetBlob.owner_id, OwnerAssetBlob.sha256, OwnerAssetBlob.size_bytes)
            ).all()
        ]
        usage_rows = [
            {"owner_id": owner, "used_bytes": used, "quota_bytes": quota}
            for owner, used, quota in db.execute(
                select(OwnerStorageUsage.owner_id, OwnerStorageUsage.used_bytes, OwnerStorageUsage.quota_bytes)
            ).all()
        ]

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        **build_quota_audit_report(current_assets, revision_assets, ledger_rows, usage_rows),
    }
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
