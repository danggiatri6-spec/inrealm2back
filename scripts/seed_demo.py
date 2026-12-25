#!/usr/bin/env python3
"""Seed a local demo Scene with a simple equirectangular sky and publish a gateway binding.

Usage (from repo root, with server already running or against the same DB):
  python scripts/seed_demo.py

Owner authentication is provisioned for real: the script uses the admin
provisioning key (INREALM_PROVISIONING_KEY, or the dev_provisioning_key file
written by scripts/run_local.sh) to create an owner credential through
POST /api/v1/admin/owners and then authenticates with the returned per-owner
API key. No shared development key exists in the backend.
"""
from __future__ import annotations

import json
import os
import struct
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = os.getenv("INREALM_PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
DATA_DIR = Path(os.getenv("INREALM_DATA_DIR", ROOT / "data"))
OWNER_ID = os.getenv("INREALM_DEMO_OWNER_ID", "local-demo-owner")
HEADERS: dict[str, str] = {}


def _provisioning_key() -> str:
    key = os.getenv("INREALM_PROVISIONING_KEY", "").strip()
    if key:
        return key
    key_file = DATA_DIR / "dev_provisioning_key"
    if key_file.is_file():
        return key_file.read_text(encoding="utf-8").strip()
    raise SystemExit(
        "INREALM_PROVISIONING_KEY is required (start the server with scripts/run_local.sh, "
        "or export the provisioning key created for your data dir)."
    )


def provision_owner_headers() -> dict[str, str]:
    """Create a real per-owner credential via the admin API and return auth headers."""
    resp = httpx.post(
        BASE + "/api/v1/admin/owners",
        headers={"X-InRealm-Provisioning-Key": _provisioning_key()},
        json={"owner_id": OWNER_ID, "label": "seed_demo local"},
        timeout=30.0,
    )
    resp.raise_for_status()
    api_key = resp.json()["api_key"]
    print("owner credential issued for", OWNER_ID)
    return {"X-API-Key": api_key}


def minimal_png_2x1() -> bytes:
    """Tiny valid 2×1 RGB PNG (equirectangular aspect) built without imaging libs."""
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    # IHDR: width=2, height=1, 8-bit RGB
    ihdr = struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0)
    # Image data: filter none + 2 pixels (R,G,B) each
    raw = b"\x00" + b"\xff\x80\x40\x40\xa0\xff"
    idat = zlib.compress(raw, 9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def minimal_glb() -> bytes:
    chunk = json.dumps({"asset": {"version": "2.0"}}).encode("utf-8")
    chunk += b" " * ((4 - len(chunk) % 4) % 4)
    total = 12 + 8 + len(chunk)
    return b"glTF" + struct.pack("<II", 2, total) + struct.pack("<II", len(chunk), 0x4E4F534A) + chunk


def main() -> None:
    health = httpx.get(BASE + "/api/health", timeout=30.0)
    health.raise_for_status()
    print("health:", health.json())

    HEADERS.update(provision_owner_headers())
    client = httpx.Client(base_url=BASE, headers=HEADERS, timeout=30.0)

    # Create scene
    r = client.post("/api/v1/scenes", json={"title": "Demo Ocean Retreat", "description": "Local demo scene", "visibility": "unlisted"})
    r.raise_for_status()
    scene = r.json()
    scene_id = scene["id"]
    print("scene:", scene_id)

    # Upload environment image
    png = minimal_png_2x1()
    r = client.put(
        f"/api/v1/scenes/{scene_id}/assets/assets/environment/sky.png",
        files={"file": ("sky.png", png, "image/png")},
    )
    r.raise_for_status()
    print("env asset:", r.json()["sha256"][:12], "...")

    # Upload a tiny GLB
    glb = minimal_glb()
    r = client.put(
        f"/api/v1/scenes/{scene_id}/assets/assets/models/marker.glb",
        files={"file": ("marker.glb", glb, "model/gltf-binary")},
    )
    r.raise_for_status()
    print("model asset:", r.json()["sha256"][:12], "...")

    manifest = {
        "format": "inrealm-scene-pack",
        "formatVersion": 1,
        "scene": {"id": scene_id, "title": "Demo Ocean Retreat"},
        "content": {
            "environment": {
                "type": "equirectangular",
                "image": "assets/environment/sky.png",
                "rotationDegrees": 0,
                "exposure": 1.0,
            },
            "models": [
                {
                    "id": "marker",
                    "name": "Marker",
                    "asset": "assets/models/marker.glb",
                    "position": [0, 0, 0],
                    "rotation": [0, 0, 0, 1],
                    "scale": [1, 1, 1],
                }
            ],
        },
    }

    r = client.post(f"/api/v1/scenes/{scene_id}/revisions", json={"manifest": manifest})
    r.raise_for_status()
    print("revision:", r.json()["revision_number"])

    # Publish (explicit action route; real PATCH is only used for metadata).
    r = client.post(f"/api/v1/scenes/{scene_id}/publish", json={})
    r.raise_for_status()
    r = client.get(f"/api/v1/scenes/{scene_id}")
    r.raise_for_status()
    assert r.json()["status"] == "published", r.json()
    print("published")

    # Gateway + binding
    r = client.post("/api/v1/gateways", json={"label": "local-dev-gateway"})
    r.raise_for_status()
    gw = r.json()
    print("gateway_id:", gw["id"])
    print("gateway_token (SAVE THIS):", gw["token"])

    r = client.post(
        "/api/v1/bindings",
        json={
            "gateway_id": gw["id"],
            "scene_id": scene_id,
            "region_name": "Local Dev",
            "region_corner": "<0, 0, 0>",
            "enabled": True,
        },
    )
    r.raise_for_status()
    print("binding:", r.json()["id"])

    # Simulate LSL presence
    r = client.post(
        "/api/v1/sl/region-presence",
        headers={"X-InRealm-Gateway": gw["token"], "Content-Type": "application/json"},
        json={
            "region_name": "Local Dev",
            "region_corner": "<0, 0, 0>",
            "gateway_owner_id": "00000000-0000-0000-0000-000000000000",
            "avatar_id": "11111111-1111-1111-1111-111111111111",
        },
    )
    r.raise_for_status()
    preview = r.json()
    print("preview_url:", preview["url"])
    print("\nOpen the preview_url in a browser to see the Scene Viewer.")


if __name__ == "__main__":
    main()