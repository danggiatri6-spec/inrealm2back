"""Tests for P0 gateway heartbeat telemetry and /api/v1/gateways/status."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_gateway_heartbeat_and_status(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'hb.db'}")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("OWNER_API_KEYS", "owner-a:key-a,owner-b:key-b")

    # Reload modules cleanly if needed or import app
    from backend.app.main import app
    from backend.app.database import Base, engine

    Base.metadata.create_all(bind=engine)
    client = TestClient(app)

    headers_a = {"X-Owner-Api-Key": "key-a"}
    headers_b = {"X-Owner-Api-Key": "key-b"}

    # 1. Create gateway for owner-a
    gw_res = client.post("/api/v1/gateways", json={"label": "viewer-01"}, headers=headers_a)
    assert gw_res.status_code == 201
    gw = gw_res.json()

    # 2. Initial status should be offline
    st_init = client.get("/api/v1/gateways/status", headers=headers_a)
    assert st_init.status_code == 200
    items = st_init.json()["items"]
    assert any(x["gateway_id"] == gw["id"] and x["online"] is False for x in items)

    # 3. Simulate SL Viewer polling /api/v1/sl/region-scenes
    sl_res = client.get(
        "/api/v1/sl/region-scenes",
        params={"region_name": "Sandbox Goguen", "region_corner": "<256, 256, 0>"},
        headers={"Authorization": f"Bearer {gw['token']}"},
    )
    assert sl_res.status_code == 200

    # 4. Status should now be online with region_name recorded
    st_after = client.get("/api/v1/gateways/status", headers=headers_a)
    assert st_after.status_code == 200
    matched = [x for x in st_after.json()["items"] if x["gateway_id"] == gw["id"]][0]
    assert matched["online"] is True
    assert matched["last_region_name"] == "Sandbox Goguen"
    assert matched["last_region_corner"] == "<256, 256, 0>"

    # 5. Tenant isolation: owner-b must not see owner-a's gateway
    st_b = client.get("/api/v1/gateways/status", headers=headers_b)
    assert st_b.status_code == 200
    assert all(x["gateway_id"] != gw["id"] for x in st_b.json()["items"])
