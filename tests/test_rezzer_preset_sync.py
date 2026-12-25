"""Tests for Rezzer Box <-> InRealm2 Scene preset mapping and bidirectional sync."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_rezzer_preset_bidirectional_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'rz.db'}")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "storage"))
    from fastapi.testclient import TestClient
    from backend.app.main import app
    from backend.app.database import Base, engine
    import backend.app.routers.owners as owners_router

    provisioning_key = "test-provisioning-key-" + "r" * 32
    monkeypatch.setattr(owners_router, "PROVISIONING_KEY", provisioning_key)

    Base.metadata.create_all(bind=engine)
    client = TestClient(app)
    issued = client.post(
        "/api/v1/admin/owners",
        headers={"X-InRealm-Provisioning-Key": provisioning_key},
        json={"owner_id": "rezzer-owner", "label": "rezzer sync test"},
    )
    assert issued.status_code == 201, issued.text
    h_owner = {"X-API-Key": issued.json()["api_key"]}

    # Create two InRealm scenes
    s1 = client.post("/api/v1/scenes", json={"title": "Island Day"}, headers=h_owner).json()
    s2 = client.post("/api/v1/scenes", json={"title": "Starry Night"}, headers=h_owner).json()

    # Create gateway & binding pointing initially to s1
    gw = client.post("/api/v1/gateways", json={"label": "skybox-gw"}, headers=h_owner).json()
    b = client.post(
        "/api/v1/bindings",
        json={"gateway_id": gw["id"], "scene_id": s1["id"], "region_name": "Halosaur"},
        headers=h_owner,
    ).json()

    # Create two Rezzer <-> InRealm presets
    p1 = client.post(
        "/api/v1/rezzer-presets",
        json={
            "binding_id": b["id"],
            "rezzer_scene_name": "SL_Island_Base",
            "inrealm_scene_id": s1["id"],
            "label": "Daytime Island",
        },
        headers=h_owner,
    )
    assert p1.status_code == 201

    p2 = client.post(
        "/api/v1/rezzer-presets",
        json={
            "binding_id": b["id"],
            "rezzer_scene_name": "SL_Starry_Loft",
            "inrealm_scene_id": s2["id"],
            "label": "Van Gogh Loft",
        },
        headers=h_owner,
    )
    assert p2.status_code == 201
    p2_id = p2.json()["id"]

    # Direction A: SL Rezz Box selects SL_Starry_Loft -> cloud binding switches to s2
    sync_sel = client.post(
        "/api/v1/sl/rezzer-sync",
        json={
            "binding_id": b["id"],
            "rezzer_scene_name": "SL_Starry_Loft",
            "action": "select",
            "occupied": True,
        },
        headers={"X-InRealm-Gateway": gw["token"]},
    )
    assert sync_sel.status_code == 200
    assert sync_sel.json()["matched_preset"] is True
    assert sync_sel.json()["inrealm_scene_id"] == s2["id"]

    # Direction B: Owner activates p1 from web frontend -> SL Rezz Box polls and gets SL_Island_Base
    act = client.post(f"/api/v1/rezzer-presets/{p1.json()['id']}/activate", headers=h_owner)
    assert act.status_code == 200
    assert act.json()["is_active"] is True

    sync_poll = client.post(
        "/api/v1/sl/rezzer-sync",
        json={"binding_id": b["id"], "action": "poll", "occupied": True},
        headers={"X-InRealm-Gateway": gw["token"]},
    )
    assert sync_poll.status_code == 200
    assert sync_poll.json()["active_rezzer_scene"] == "SL_Island_Base"
    assert sync_poll.json()["inrealm_scene_id"] == s1["id"]

    # Clean up preset
    del_res = client.delete(f"/api/v1/rezzer-presets/{p2_id}", headers=h_owner)
    assert del_res.status_code == 204
