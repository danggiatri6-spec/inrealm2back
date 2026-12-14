#!/usr/bin/env python3
"""Export the FastAPI application's OpenAPI document deterministically.

Run from the repository root:
    python scripts/export_openapi.py
    python scripts/export_openapi.py --check
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))


def build_document() -> str:
    # Importing the application reads configuration and creates its local data
    # directory. Keep export/check side effects isolated from the working tree.
    previous_data_dir = os.environ.get("INREALM_DATA_DIR")
    with tempfile.TemporaryDirectory(prefix="inrealm-openapi-") as temp_dir:
        os.environ["INREALM_DATA_DIR"] = temp_dir
        try:
            from app.main import app

            document = app.openapi()
        finally:
            if previous_data_dir is None:
                os.environ.pop("INREALM_DATA_DIR", None)
            else:
                os.environ["INREALM_DATA_DIR"] = previous_data_dir
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "docs/contracts/openapi-v1.json",
        help="Output file (default: docs/contracts/openapi-v1.json)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail if the checked-in document differs from the current FastAPI schema.",
    )
    args = parser.parse_args()

    expected = build_document()
    output = args.output if args.output.is_absolute() else ROOT / args.output

    if args.check:
        if not output.is_file():
            print(f"OpenAPI artifact is missing: {output}", file=sys.stderr)
            return 1
        actual = output.read_text(encoding="utf-8")
        if actual != expected:
            print(
                "OpenAPI artifact is out of date. Run: python scripts/export_openapi.py",
                file=sys.stderr,
            )
            return 1
        print(f"OpenAPI artifact is current: {output.relative_to(ROOT)}")
        return 0

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(expected, encoding="utf-8", newline="\n")
    try:
        display_path = output.relative_to(ROOT)
    except ValueError:
        display_path = output
    print(f"Wrote {display_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
