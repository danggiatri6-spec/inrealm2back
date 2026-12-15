"""Integration bridge between RentalBox leases and InRealm2 RegionBindings."""
from __future__ import annotations

from dataclasses import dataclass
import httpx


@dataclass
class BridgeConfig:
    rental_api_base: str
    rental_admin_key: str
    inrealm_api_base: str
    inrealm_owner_key: str
    gateway_id: str


def sync_unit_leases_to_bindings(cfg: BridgeConfig, binding_map: dict[str, int]) -> list[dict]:
    """
    Synchronize active/grace leases from RentalBox to InRealm2 RegionBindings:
    - Active or grace_period lease -> enable binding (enabled=True)
    - Expired, terminated, or no active lease -> disable binding (enabled=False)
    binding_map maps `unit_code` -> `binding_id`.
    """
    r_headers = {"X-API-Key": cfg.rental_admin_key}
    i_headers = {"X-API-Key": cfg.inrealm_owner_key}
    results: list[dict] = []

    with httpx.Client(timeout=15.0) as client:
        units_resp = client.get(f"{cfg.rental_api_base.rstrip('/')}/api/v1/units", headers=r_headers)
        units_resp.raise_for_status()
        units = units_resp.json()

        for u in units:
            code = u.get("unit_code")
            binding_id = binding_map.get(code)
            if not binding_id:
                continue
            lease = u.get("active_lease")
            should_enable = bool(lease and lease.get("status") in {"active", "grace_period"})
            patch_resp = client.patch(
                f"{cfg.inrealm_api_base.rstrip('/')}/api/v1/bindings/{binding_id}",
                headers=i_headers,
                json={"enabled": should_enable},
            )
            patch_resp.raise_for_status()
            results.append({
                "unit_code": code,
                "binding_id": binding_id,
                "enabled": should_enable,
                "tenant_name": lease.get("tenant_name") if lease else None,
            })

    return results
