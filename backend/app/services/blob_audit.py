"""Read-only report of old content-addressed blobs with no database references."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Iterable

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def digest_from_storage_key(key: str, *, prefix: str = "") -> str | None:
    """Return a digest only for the exact two-level sharded key layout."""
    normalized = key
    clean_prefix = prefix.strip("/")
    if clean_prefix:
        expected = clean_prefix + "/"
        if not normalized.startswith(expected):
            return None
        normalized = normalized[len(expected):]
    parts = normalized.split("/")
    if len(parts) != 3:
        return None
    first, second, digest = parts
    if (
        not _SHA256_RE.fullmatch(digest)
        or first != digest[:2]
        or second != digest[2:4]
    ):
        return None
    return digest


def find_orphan_candidates(
    objects: Iterable[dict],
    referenced_digests: set[str],
    *,
    older_than: datetime,
    prefix: str = "",
) -> tuple[list[dict], int]:
    """Return old, unreferenced content-addressed objects; never deletes anything."""
    if older_than.tzinfo is None:
        older_than = older_than.replace(tzinfo=timezone.utc)
    candidates: list[dict] = []
    unrecognized = 0
    for item in objects:
        digest = digest_from_storage_key(str(item["key"]), prefix=prefix)
        if digest is None:
            unrecognized += 1
            continue
        modified = item["last_modified"]
        if isinstance(modified, str):
            modified = datetime.fromisoformat(modified.replace("Z", "+00:00"))
        if modified.tzinfo is None:
            modified = modified.replace(tzinfo=timezone.utc)
        if modified >= older_than or digest in referenced_digests:
            continue
        candidates.append(
            {
                "sha256": digest,
                "key": str(item["key"]),
                "size_bytes": int(item["size"]),
                "last_modified": modified.astimezone(timezone.utc).isoformat(),
            }
        )
    candidates.sort(key=lambda row: row["sha256"])
    return candidates, unrecognized


def verify_referenced_blobs(
    digests: Iterable[str],
    read_bytes,
) -> dict:
    """Verify referenced objects without mutating storage or database state.

    The reader must return bytes or None for a missing object. Exceptions are
    classified as unavailable and are deliberately not copied into the report,
    because provider errors may contain sensitive endpoint or credential data.
    """
    verified: list[str] = []
    missing: list[str] = []
    corrupt: list[str] = []
    unavailable: list[str] = []
    unique_digests = sorted(set(digests))
    for digest in unique_digests:
        if not _SHA256_RE.fullmatch(digest):
            corrupt.append(digest)
            continue
        try:
            payload = read_bytes(digest)
        except ValueError:
            corrupt.append(digest)
            continue
        except Exception:
            unavailable.append(digest)
            continue
        if payload is None:
            missing.append(digest)
            continue
        if hashlib.sha256(payload).hexdigest() != digest:
            corrupt.append(digest)
        else:
            verified.append(digest)
    return {
        "checked_count": len(unique_digests),
        "verified_count": len(verified),
        "missing_count": len(missing),
        "corrupt_count": len(corrupt),
        "unavailable_count": len(unavailable),
        "verified": verified,
        "missing": missing,
        "corrupt": corrupt,
        "unavailable": unavailable,
    }
