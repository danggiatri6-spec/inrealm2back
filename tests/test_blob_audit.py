from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
import hashlib

from backend.app.services.blob_audit import (
    digest_from_storage_key,
    find_orphan_candidates,
    verify_referenced_blobs,
)


class BlobAuditTests(unittest.TestCase):
    def test_digest_parser_requires_exact_sharded_key_and_prefix(self) -> None:
        digest = "ab" + "cd" + "1" * 60
        self.assertEqual(
            digest_from_storage_key(f"inrealm2/assets/ab/cd/{digest}", prefix="inrealm2/assets"),
            digest,
        )
        self.assertIsNone(digest_from_storage_key(f"other/ab/cd/{digest}", prefix="inrealm2/assets"))
        self.assertIsNone(digest_from_storage_key(f"inrealm2/assets/aa/cd/{digest}", prefix="inrealm2/assets"))
        self.assertIsNone(digest_from_storage_key(f"inrealm2/assets/ab/cd/{digest}.tmp", prefix="inrealm2/assets"))
        self.assertIsNone(digest_from_storage_key(f"ab/cd/{digest}/extra"))

    def test_only_old_unreferenced_objects_are_reported(self) -> None:
        now = datetime.now(timezone.utc)
        orphan = "ab" + "cd" + "2" * 60
        referenced = "ef" + "01" + "3" * 60
        young = "12" + "34" + "4" * 60
        objects = [
            {"key": f"ab/cd/{orphan}", "size": 17, "last_modified": now - timedelta(days=2)},
            {"key": f"ef/01/{referenced}", "size": 19, "last_modified": now - timedelta(days=2)},
            {"key": f"12/34/{young}", "size": 23, "last_modified": now},
            {"key": "stray/object.tmp", "size": 1, "last_modified": now - timedelta(days=3)},
        ]
        candidates, unrecognized = find_orphan_candidates(
            objects,
            {referenced},
            older_than=now - timedelta(hours=24),
        )
        self.assertEqual([row["sha256"] for row in candidates], [orphan])
        self.assertEqual(candidates[0]["size_bytes"], 17)
        self.assertEqual(unrecognized, 1)

    def test_audit_normalizes_naive_timestamps_as_utc(self) -> None:
        digest = "ab" + "cd" + "5" * 60
        candidates, _ = find_orphan_candidates(
            [{"key": f"ab/cd/{digest}", "size": 4, "last_modified": "2020-01-01T00:00:00"}],
            set(),
            older_than=datetime(2021, 1, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(candidates[0]["last_modified"], "2020-01-01T00:00:00+00:00")


    def test_referenced_blob_verification_classifies_verified_missing_and_corrupt(self) -> None:
        valid = b"valid asset"
        valid_digest = hashlib.sha256(valid).hexdigest()
        missing_digest = "1" * 64
        corrupt_digest = "2" * 64
        payloads = {valid_digest: valid, corrupt_digest: b"wrong bytes"}
        report = verify_referenced_blobs(
            [valid_digest, missing_digest, corrupt_digest, valid_digest],
            lambda digest: payloads.get(digest),
        )
        self.assertEqual(report["checked_count"], 3)
        self.assertEqual(report["verified"], [valid_digest])
        self.assertEqual(report["missing"], [missing_digest])
        self.assertEqual(report["corrupt"], [corrupt_digest])
        self.assertEqual(report["unavailable_count"], 0)

    def test_referenced_blob_verification_fails_closed_on_provider_errors(self) -> None:
        digest = "a" * 64
        def unavailable(_digest: str):
            raise RuntimeError("provider credentials and endpoint must not leak")
        report = verify_referenced_blobs([digest], unavailable)
        self.assertEqual(report["unavailable"], [digest])
        self.assertNotIn("credentials", str(report))

    def test_referenced_blob_verification_marks_invalid_digest_as_corrupt(self) -> None:
        report = verify_referenced_blobs(["not-a-digest"], lambda _digest: b"")
        self.assertEqual(report["corrupt"], ["not-a-digest"])


if __name__ == "__main__":
    unittest.main()
