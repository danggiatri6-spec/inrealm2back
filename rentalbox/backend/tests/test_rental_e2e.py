"""End-to-end tests for the SL Rental Box backend + Group Bot invite/eject lifecycle."""
from __future__ import annotations

import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class RentalSystemE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = TemporaryDirectory()
        os.environ["RENTAL_DATABASE_URL"] = f"sqlite:///{Path(self.tmpdir.name) / 'test.db'}"
        os.environ["RENTAL_ADMIN_API_KEY"] = "test-admin-key"
        os.environ["RENTAL_SL_SHARED_SECRET"] = "test-sl-secret"
        os.environ["RENTAL_GROUP_BOT_PROVIDER"] = "mock"
        os.environ["RENTAL_DEFAULT_GROUP_UUID"] = "grp-0000-1111"

        for mod in list(sys.modules):
            if mod == "app" or mod.startswith("app."):
                del sys.modules[mod]

        from fastapi.testclient import TestClient
        from app.main import app
        from app.security import compute_sl_signature

        self.client = TestClient(app)
        self.client.__enter__()
        self.sign = compute_sl_signature
        self.admin_headers = {"X-API-Key": "test-admin-key"}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmpdir.cleanup()

    def test_rental_group_bot_invite_friends_and_eject_all_on_expiry(self):
        # 1. Create unit with group_uuid and max_co_tenants=2
        res = self.client.post(
            "/api/v1/units",
            headers=self.admin_headers,
            json={
                "unit_code": "SKY-101",
                "name": "Cloud Island Skybox #101",
                "region_name": "Halosaur",
                "prim_allowance": 300,
                "price_per_week": 250,
                "grace_hours": 0,
                "group_uuid": "grp-0000-1111",
                "max_co_tenants": 2,
            },
        )
        self.assertEqual(res.status_code, 201)

        # 2. Tenant pays -> Group Bot automatically sends invite to primary tenant
        ts = int(time.time())
        pay_sig = self.sign(ts, "SKY-101", "tx-001", "av-tenant-1", 250)
        pay = self.client.post(
            "/api/v1/sl/payment",
            json={
                "tx_id": "tx-001",
                "unit_code": "SKY-101",
                "payer_uuid": "av-tenant-1",
                "payer_name": "Alice Resident",
                "amount_linden": 250,
                "timestamp": ts,
                "signature": pay_sig,
            },
        )
        self.assertEqual(pay.status_code, 200)

        # 3. Tenant invites two friends -> Group Bot sends invites to both
        for uid, uname in [("av-friend-1", "Bob Friend"), ("av-friend-2", "Carol Friend")]:
            co_sig = self.sign(ts, "SKY-101", "av-tenant-1", "add", uid)
            co = self.client.post(
                "/api/v1/sl/co-tenant",
                json={
                    "unit_code": "SKY-101",
                    "actor_uuid": "av-tenant-1",
                    "action": "add",
                    "target_uuid": uid,
                    "target_name": uname,
                    "timestamp": ts,
                    "signature": co_sig,
                },
            )
            self.assertEqual(co.status_code, 200)

        # 4. Third friend exceeds max_co_tenants=2 -> rejected
        over_sig = self.sign(ts, "SKY-101", "av-tenant-1", "add", "av-friend-3")
        over = self.client.post(
            "/api/v1/sl/co-tenant",
            json={
                "unit_code": "SKY-101",
                "actor_uuid": "av-tenant-1",
                "action": "add",
                "target_uuid": "av-friend-3",
                "target_name": "Dave Over",
                "timestamp": ts,
                "signature": over_sig,
            },
        )
        self.assertEqual(over.status_code, 400)

        # Verify 3 invite tasks were dispatched
        tasks = self.client.get("/api/v1/group-bot/tasks", headers=self.admin_headers).json()
        invites = [t for t in tasks if t["action"] == "invite" and t["status"] == "sent"]
        self.assertEqual({t["avatar_uuid"] for t in invites}, {"av-tenant-1", "av-friend-1", "av-friend-2"})

        # 5. Fast-forward lease expiration and run sweep -> tenant + BOTH friends ejected together
        from app.database import SessionLocal
        from app.models import Lease

        with SessionLocal() as db:
            lease = db.query(Lease).first()
            lease.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
            db.commit()

        sweep = self.client.post("/api/v1/leases/sweep", headers=self.admin_headers)
        self.assertEqual(sweep.status_code, 200)
        self.assertEqual(sweep.json()["expired_and_released"], 1)
        self.assertEqual(sweep.json()["group_eject_tasks"], 3)

        tasks_after = self.client.get("/api/v1/group-bot/tasks", headers=self.admin_headers).json()
        ejects = [t for t in tasks_after if t["action"] == "eject" and t["status"] == "sent"]
        self.assertEqual({t["avatar_uuid"] for t in ejects}, {"av-tenant-1", "av-friend-1", "av-friend-2"})



    def test_prim_counter_over_limit_restricts_and_restores_role(self):
        # 1. Create unit with prim_allowance=100 and no_rez_role_uuid
        res = self.client.post(
            "/api/v1/units",
            headers=self.admin_headers,
            json={
                "unit_code": "PARCEL-01",
                "name": "Mainland Lot #1",
                "region_name": "Halosaur",
                "parcel_uuid": "parcel-uuid-999",
                "prim_allowance": 100,
                "price_per_week": 200,
                "group_uuid": "grp-0000-1111",
                "group_role_uuid": "role-tenant-normal",
                "no_rez_role_uuid": "role-no-rez-restricted",
            },
        )
        self.assertEqual(res.status_code, 201)

        ts = int(time.time())
        pay_sig = self.sign(ts, "PARCEL-01", "tx-p1", "av-t1", 200)
        self.client.post(
            "/api/v1/sl/payment",
            json={
                "tx_id": "tx-p1",
                "unit_code": "PARCEL-01",
                "payer_uuid": "av-t1",
                "payer_name": "Tenant One",
                "amount_linden": 200,
                "timestamp": ts,
                "signature": pay_sig,
            },
        )
        co_sig = self.sign(ts, "PARCEL-01", "av-t1", "add", "av-f1")
        self.client.post(
            "/api/v1/sl/co-tenant",
            json={
                "unit_code": "PARCEL-01",
                "actor_uuid": "av-t1",
                "action": "add",
                "target_uuid": "av-f1",
                "target_name": "Friend One",
                "timestamp": ts,
                "signature": co_sig,
            },
        )

        # 2. Prim Counter reports 70 + 45 = 115 prims (> 100) -> restrict_role for both
        p_sig = self.sign(ts, "parcel-uuid-999", "prim_report")
        rep1 = self.client.post(
            "/api/v1/sl/prim-report",
            json={
                "parcel_uuid": "parcel-uuid-999",
                "region_name": "Halosaur",
                "usage_by_owner": {"av-t1": 70, "av-f1": 45},
                "timestamp": ts,
                "signature": p_sig,
            },
        )
        self.assertEqual(rep1.status_code, 200)
        self.assertEqual(rep1.json()["over_limit_units"], 1)
        self.assertEqual(rep1.json()["alerts"][0]["action"], "restricted")

        tasks = self.client.get("/api/v1/group-bot/tasks", headers=self.admin_headers).json()
        restricted = [t for t in tasks if t["action"] == "restrict_role"]
        self.assertEqual({t["avatar_uuid"] for t in restricted}, {"av-t1", "av-f1"})
        self.assertTrue(all(t["role_uuid"] == "role-no-rez-restricted" for t in restricted))

        # 3. Prim Counter reports 50 + 30 = 80 prims (<= 100) -> restore_role for both
        rep2 = self.client.post(
            "/api/v1/sl/prim-report",
            json={
                "parcel_uuid": "parcel-uuid-999",
                "region_name": "Halosaur",
                "usage_by_owner": {"av-t1": 50, "av-f1": 30},
                "timestamp": ts,
                "signature": p_sig,
            },
        )
        self.assertEqual(rep2.status_code, 200)
        self.assertEqual(rep2.json()["over_limit_units"], 0)
        self.assertEqual(rep2.json()["alerts"][0]["action"], "restored")

        tasks2 = self.client.get("/api/v1/group-bot/tasks", headers=self.admin_headers).json()
        restored = [t for t in tasks2 if t["action"] == "restore_role"]
        self.assertEqual({t["avatar_uuid"] for t in restored}, {"av-t1", "av-f1"})
        self.assertTrue(all(t["role_uuid"] == "role-tenant-normal" for t in restored))



    def test_24h_over_limit_returns_friends_first_and_extra_prims_prorated_by_hour(self):
        # 1. Create unit: 100 base prims, L$2/extra prim/week, 24h return grace
        res = self.client.post(
            "/api/v1/units",
            headers=self.admin_headers,
            json={
                "unit_code": "SKY-EX-01",
                "name": "Extra Prim Suite",
                "region_name": "Halosaur",
                "parcel_uuid": "parcel-ex-01",
                "prim_allowance": 100,
                "extra_prim_price_per_week": 2.0,
                "max_extra_prims": 200,
                "prim_return_grace_hours": 24,
                "price_per_week": 200,
                "group_uuid": "grp-0000-1111",
                "group_role_uuid": "role-normal",
                "no_rez_role_uuid": "role-norez",
            },
        )
        self.assertEqual(res.status_code, 201)

        ts = int(time.time())
        # Rent for 1 week (168 hours)
        self.client.post(
            "/api/v1/sl/payment",
            json={
                "tx_id": "tx-ex-rent",
                "unit_code": "SKY-EX-01",
                "payer_uuid": "av-t1",
                "payer_name": "Tenant One",
                "amount_linden": 200,
                "timestamp": ts,
                "signature": self.sign(ts, "SKY-EX-01", "tx-ex-rent", "av-t1", 200),
            },
        )
        # Add friend
        self.client.post(
            "/api/v1/sl/co-tenant",
            json={
                "unit_code": "SKY-EX-01",
                "actor_uuid": "av-t1",
                "action": "add",
                "target_uuid": "av-f1",
                "target_name": "Friend One",
                "timestamp": ts,
                "signature": self.sign(ts, "SKY-EX-01", "av-t1", "add", "av-f1"),
            },
        )

        # 2. Report over-limit: tenant=80, friend=40 (total=120 > 100, excess=20)
        p_sig = self.sign(ts, "parcel-ex-01", "prim_report")
        r1 = self.client.post(
            "/api/v1/sl/prim-report",
            json={
                "parcel_uuid": "parcel-ex-01",
                "region_name": "Halosaur",
                "usage_by_owner": {"av-t1": 80, "av-f1": 40},
                "timestamp": ts,
                "signature": p_sig,
            },
        )
        self.assertEqual(r1.json()["alerts"][0]["action"], "restricted")

        # Fast-forward prim_over_limit_since by 25 hours -> must return ONLY friend (40 >= 20 excess)
        from app.database import SessionLocal
        from app.models import RentalUnit, Lease
        with SessionLocal() as db:
            u = db.query(RentalUnit).filter(RentalUnit.unit_code == "SKY-EX-01").one()
            u.prim_over_limit_since = datetime.now(timezone.utc) - timedelta(hours=25)
            # Also set lease remaining time to exactly 84 hours (half a week)
            l = db.query(Lease).filter(Lease.unit_id == u.id).one()
            l.expires_at = datetime.now(timezone.utc) + timedelta(hours=84)
            db.commit()

        r2 = self.client.post(
            "/api/v1/sl/prim-report",
            json={
                "parcel_uuid": "parcel-ex-01",
                "region_name": "Halosaur",
                "usage_by_owner": {"av-t1": 80, "av-f1": 40},
                "timestamp": ts,
                "signature": p_sig,
            },
        )
        alert2 = r2.json()["alerts"][0]
        self.assertEqual(alert2["action"], "return_objects")
        self.assertEqual(alert2["return_targets"], ["av-f1"])

        # 3. Co-tenant (共享人) requests quote for +50 extra prims with ~84h left
        # Cost = ceil(50 * 2.0 * (84/168)) = 50 L$
        q_sig = self.sign(ts, "SKY-EX-01", "av-f1", 50, "extra_prims")
        q_res = self.client.post(
            "/api/v1/sl/extra-prims/quote",
            json={
                "unit_code": "SKY-EX-01",
                "actor_uuid": "av-f1",
                "extra_prims": 50,
                "timestamp": ts,
                "signature": q_sig,
            },
        )
        self.assertEqual(q_res.status_code, 200)
        cost = q_res.json()["cost_linden"]
        self.assertEqual(cost, 50)

        # 4. Co-tenant pays L$50 -> extra_prims added (new limit 150 >= 120) -> role auto-restored!
        pay_ex_sig = self.sign(ts, "SKY-EX-01", "tx-ex-pay", "av-f1", cost)
        pay_ex = self.client.post(
            "/api/v1/sl/payment",
            json={
                "tx_id": "tx-ex-pay",
                "unit_code": "SKY-EX-01",
                "payer_uuid": "av-f1",
                "payer_name": "Friend One",
                "amount_linden": cost,
                "timestamp": ts,
                "signature": pay_ex_sig,
            },
        )
        self.assertEqual(pay_ex.status_code, 200)
        self.assertEqual(pay_ex.json()["prim_allowance"], 150)



    def test_lease_expiry_immediately_queues_and_dispatches_return_all_objects(self):
        # 1. Create unit with grace_hours=0
        res = self.client.post(
            "/api/v1/units",
            headers=self.admin_headers,
            json={
                "unit_code": "EXP-RET-01",
                "name": "Expiry Return Lot",
                "region_name": "Halosaur",
                "parcel_uuid": "parcel-exp-01",
                "prim_allowance": 150,
                "price_per_week": 200,
                "grace_hours": 0,
                "group_uuid": "grp-0000-1111",
            },
        )
        self.assertEqual(res.status_code, 201)

        ts = int(time.time())
        self.client.post(
            "/api/v1/sl/payment",
            json={
                "tx_id": "tx-exp-1",
                "unit_code": "EXP-RET-01",
                "payer_uuid": "av-exp-tenant",
                "payer_name": "Exp Tenant",
                "amount_linden": 200,
                "timestamp": ts,
                "signature": self.sign(ts, "EXP-RET-01", "tx-exp-1", "av-exp-tenant", 200),
            },
        )
        self.client.post(
            "/api/v1/sl/co-tenant",
            json={
                "unit_code": "EXP-RET-01",
                "actor_uuid": "av-exp-tenant",
                "action": "add",
                "target_uuid": "av-exp-friend",
                "target_name": "Exp Friend",
                "timestamp": ts,
                "signature": self.sign(ts, "EXP-RET-01", "av-exp-tenant", "add", "av-exp-friend"),
            },
        )

        # 2. Fast-forward lease past expiration
        from app.database import SessionLocal
        from app.models import Lease, RentalUnit
        with SessionLocal() as db:
            u = db.query(RentalUnit).filter(RentalUnit.unit_code == "EXP-RET-01").one()
            l = db.query(Lease).filter(Lease.unit_id == u.id).one()
            l.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            db.commit()

        # 3. Prim Counter polls /api/v1/sl/prim-report -> immediately triggers expiry sweep & returns pending_returns
        p_sig = self.sign(ts, "parcel-exp-01", "prim_report")
        rep = self.client.post(
            "/api/v1/sl/prim-report",
            json={
                "parcel_uuid": "parcel-exp-01",
                "region_name": "Halosaur",
                "usage_by_owner": {"av-exp-tenant": 50, "av-exp-friend": 20},
                "timestamp": ts,
                "signature": p_sig,
            },
        )
        self.assertEqual(rep.status_code, 200)
        pending = rep.json()["pending_returns"]
        self.assertEqual({x["target_uuid"] for x in pending}, {"av-exp-tenant", "av-exp-friend"})
        self.assertTrue(all(x["reason"] == "lease_expired" for x in pending))

        # 4. Second poll should not re-dispatch already dispatched tasks
        rep2 = self.client.post(
            "/api/v1/sl/prim-report",
            json={
                "parcel_uuid": "parcel-exp-01",
                "region_name": "Halosaur",
                "usage_by_owner": {},
                "timestamp": ts,
                "signature": p_sig,
            },
        )
        self.assertEqual(rep2.json()["pending_returns"], [])



    def test_batch_vertical_self_replication_and_auto_numbering(self):
        # 1. Create Master Unit #1 (SKY-101)
        res = self.client.post(
            "/api/v1/units",
            headers=self.admin_headers,
            json={
                "unit_code": "SKY-101",
                "name": "Cloud Tower #101",
                "region_name": "Halosaur",
                "parcel_uuid": "parcel-tower-1",
                "prim_allowance": 200,
                "price_per_week": 300,
                "extra_prim_price_per_week": 1.5,
            },
        )
        self.assertEqual(res.status_code, 201)

        # 2. Trigger vertical batch replication: total 4 units, height_step=120m
        rep = self.client.post(
            "/api/v1/units/batch-replicate",
            headers=self.admin_headers,
            json={
                "master_unit_code": "SKY-101",
                "master_slurl": "http://maps.secondlife.com/secondlife/Halosaur/128/128/500",
                "total_count": 4,
                "height_step": 120.0,
                "start_binding_id": 10,
                "deploy_rental_box": True,
                "deploy_skybox_hub": True,
            },
        )
        self.assertEqual(rep.status_code, 201)
        data = rep.json()
        self.assertEqual(data["master_name"], "Halosaur #1")
        self.assertEqual(data["created_units"], ["Halosaur-2", "Halosaur-3", "Halosaur-4"])
        self.assertEqual([c["name"] for c in data["clones"]], ["Halosaur #2", "Halosaur #3", "Halosaur #4"])
        self.assertEqual([c["z_offset"] for c in data["clones"]], [120.0, 240.0, 360.0])
        self.assertEqual([c["binding_id"] for c in data["clones"]], [11, 12, 13])
        self.assertEqual(data["master_slurl"], "http://maps.secondlife.com/secondlife/Halosaur/128/128/500")
        self.assertEqual(
            [c["slurl"] for c in data["clones"]],
            [
                "http://maps.secondlife.com/secondlife/Halosaur/128/128/620",
                "http://maps.secondlife.com/secondlife/Halosaur/128/128/740",
                "http://maps.secondlife.com/secondlife/Halosaur/128/128/860",
            ],
        )

        # 3. Master Rental Box polls /api/v1/sl/deploy-commands -> receives 3 clones
        ts = int(time.time())
        sig_rb = self.sign(ts, "SKY-101", "rental_box", "deploy")
        poll_rb = self.client.get(
            "/api/v1/sl/deploy-commands",
            params={"unit_code": "SKY-101", "target_type": "rental_box", "timestamp": ts, "signature": sig_rb},
        )
        self.assertEqual(poll_rb.status_code, 200)
        self.assertTrue(poll_rb.json()["has_job"])
        self.assertEqual(len(poll_rb.json()["clones"]), 3)

        # Second poll returns has_job=False (already dispatched)
        poll_rb2 = self.client.get(
            "/api/v1/sl/deploy-commands",
            params={"unit_code": "SKY-101", "target_type": "rental_box", "timestamp": ts, "signature": sig_rb},
        )
        self.assertFalse(poll_rb2.json()["has_job"])

        # 4. Master Skybox Hub / Rezzer polls independently -> receives same 3 clones
        sig_hub = self.sign(ts, "SKY-101", "skybox_hub", "deploy")
        poll_hub = self.client.get(
            "/api/v1/sl/deploy-commands",
            params={"unit_code": "SKY-101", "target_type": "skybox_hub", "timestamp": ts, "signature": sig_hub},
        )
        self.assertEqual(poll_hub.status_code, 200)
        self.assertTrue(poll_hub.json()["has_job"])
        self.assertEqual(poll_hub.json()["master_name"], "Halosaur #1")
        self.assertEqual([c["name"] for c in poll_hub.json()["clones"]], ["Halosaur #2", "Halosaur #3", "Halosaur #4"])


if __name__ == "__main__":
    unittest.main()
