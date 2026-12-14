from __future__ import annotations

import unittest

from backend.app.services.quota_audit import build_quota_audit_report


class QuotaAuditTests(unittest.TestCase):
    def test_consistent_current_and_historical_references_are_clean(self) -> None:
        report = build_quota_audit_report(
            [{"owner_id": "o1", "sha256": "a" * 64, "size_bytes": 10}],
            [{"owner_id": "o1", "sha256": "a" * 64, "size_bytes": 10}],
            [{"owner_id": "o1", "sha256": "a" * 64, "size_bytes": 10}],
            [{"owner_id": "o1", "used_bytes": 10, "quota_bytes": 100}],
        )
        self.assertTrue(all(count == 0 for count in report["issue_counts"].values()))
        self.assertFalse(report["mutations_performed"])

    def test_reports_missing_stale_wrong_size_and_usage_drift(self) -> None:
        report = build_quota_audit_report(
            [
                {"owner_id": "o1", "sha256": "a" * 64, "size_bytes": 10},
                {"owner_id": "o1", "sha256": "b" * 64, "size_bytes": 20},
                {"owner_id": "o1", "sha256": "c" * 64, "size_bytes": 30},
                {"owner_id": "o1", "sha256": "c" * 64, "size_bytes": 31},
            ],
            [],
            [
                {"owner_id": "o1", "sha256": "a" * 64, "size_bytes": 11},
                {"owner_id": "o1", "sha256": "d" * 64, "size_bytes": 40},
            ],
            [{"owner_id": "o1", "used_bytes": 999, "quota_bytes": 100}],
        )
        self.assertEqual(report["issue_counts"]["missing_ledger_rows"], 2)
        self.assertEqual(report["issue_counts"]["unexpected_ledger_rows"], 1)
        self.assertEqual(report["issue_counts"]["ledger_size_mismatches"], 1)
        self.assertEqual(report["issue_counts"]["conflicting_reference_sizes"], 1)
        self.assertEqual(report["issue_counts"]["usage_total_mismatches"], 1)
        self.assertEqual(report["issue_counts"]["owners_over_quota"], 1)
        self.assertFalse(report["mutations_performed"])

    def test_reports_missing_usage_row_even_when_ledger_is_empty(self) -> None:
        report = build_quota_audit_report(
            [{"owner_id": "o2", "sha256": "e" * 64, "size_bytes": 7}],
            [],
            [],
            [],
        )
        self.assertEqual(report["issue_counts"]["missing_ledger_rows"], 1)
        self.assertEqual(report["issue_counts"]["missing_usage_rows"], 1)
        self.assertEqual(report["issue_counts"]["usage_total_mismatches"], 1)


if __name__ == "__main__":
    unittest.main()
