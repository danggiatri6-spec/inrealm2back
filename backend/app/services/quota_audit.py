"""Read-only consistency report for per-owner logical storage quota ledgers."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable


def build_quota_audit_report(
    current_assets: Iterable[dict],
    revision_assets: Iterable[dict],
    ledger_rows: Iterable[dict],
    usage_rows: Iterable[dict],
) -> dict:
    """Compare all retained asset references with owner/digest ledger and usage totals.

    Input rows use owner_id, sha256 and size_bytes; usage rows additionally use
    used_bytes and quota_bytes. This function is pure and never mutates records.
    """
    expected_sizes: dict[tuple[str, str], set[int]] = defaultdict(set)
    for row in (*list(current_assets), *list(revision_assets)):
        expected_sizes[(str(row["owner_id"]), str(row["sha256"]))].add(int(row["size_bytes"]))

    ledger: dict[tuple[str, str], int] = {}
    for row in ledger_rows:
        key = (str(row["owner_id"]), str(row["sha256"]))
        ledger[key] = int(row["size_bytes"])

    usage = {
        str(row["owner_id"]): {
            "used_bytes": int(row["used_bytes"]),
            "quota_bytes": int(row["quota_bytes"]),
        }
        for row in usage_rows
    }

    conflicts = [
        {"owner_id": owner, "sha256": digest, "sizes": sorted(sizes)}
        for (owner, digest), sizes in sorted(expected_sizes.items())
        if len(sizes) > 1
    ]
    missing_ledger = [
        {"owner_id": owner, "sha256": digest, "expected_size_bytes": max(sizes)}
        for (owner, digest), sizes in sorted(expected_sizes.items())
        if (owner, digest) not in ledger
    ]
    unexpected_ledger = [
        {"owner_id": owner, "sha256": digest, "ledger_size_bytes": size}
        for (owner, digest), size in sorted(ledger.items())
        if (owner, digest) not in expected_sizes
    ]
    size_mismatches = [
        {
            "owner_id": owner,
            "sha256": digest,
            "expected_sizes": sorted(expected_sizes[(owner, digest)]),
            "ledger_size_bytes": ledger[(owner, digest)],
        }
        for owner, digest in sorted(expected_sizes)
        if (owner, digest) in ledger
        and (
            len(expected_sizes[(owner, digest)]) != 1
            or ledger[(owner, digest)] not in expected_sizes[(owner, digest)]
        )
    ]

    ledger_totals: dict[str, int] = defaultdict(int)
    for (owner, _digest), size in ledger.items():
        ledger_totals[owner] += size

    usage_mismatches = []
    for owner in sorted(set(ledger_totals) | set(usage) | {owner for owner, _digest in expected_sizes}):
        row = usage.get(owner)
        actual = ledger_totals.get(owner, 0)
        if row is None:
            usage_mismatches.append({
                "owner_id": owner,
                "ledger_total_bytes": actual,
                "usage_row_missing": True,
            })
        elif row["used_bytes"] != actual:
            usage_mismatches.append({
                "owner_id": owner,
                "ledger_total_bytes": actual,
                "used_bytes": row["used_bytes"],
                "usage_row_missing": False,
            })

    missing_usage_rows = [
        owner for owner in sorted({owner for owner, _digest in expected_sizes})
        if owner not in usage
    ]
    over_quota = [
        {
            "owner_id": owner,
            "used_bytes": row["used_bytes"],
            "quota_bytes": row["quota_bytes"],
        }
        for owner, row in sorted(usage.items())
        if row["used_bytes"] > row["quota_bytes"]
    ]

    issues = {
        "conflicting_reference_sizes": conflicts,
        "missing_ledger_rows": missing_ledger,
        "unexpected_ledger_rows": unexpected_ledger,
        "ledger_size_mismatches": size_mismatches,
        "usage_total_mismatches": usage_mismatches,
        "missing_usage_rows": missing_usage_rows,
        "owners_over_quota": over_quota,
    }
    return {
        "reference_digest_count": len(expected_sizes),
        "ledger_digest_count": len(ledger),
        "owner_count": len(set(usage) | {owner for owner, _digest in expected_sizes}),
        "issue_counts": {name: len(rows) for name, rows in issues.items()},
        "issues": issues,
        "mutations_performed": False,
    }
