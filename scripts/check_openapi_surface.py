#!/usr/bin/env python3
"""Validate that the generated OpenAPI document retains the Viewer/Owner API surface."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REQUIRED_SECURITY_SCHEMES = {
    "OwnerApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
    "OwnerBearer": {"type": "http", "scheme": "bearer"},
    "ProvisioningKey": {
        "type": "apiKey",
        "in": "header",
        "name": "X-InRealm-Provisioning-Key",
    },
    "GatewayToken": {"type": "apiKey", "in": "header", "name": "X-InRealm-Gateway"},
}
OWNER_SECURITY = [{"OwnerApiKey": []}, {"OwnerBearer": []}]
PROVISIONING_SECURITY = [{"ProvisioningKey": []}]
GATEWAY_SECURITY = [{"GatewayToken": []}]

REQUIRED_OPERATIONS = {
    "/api/v1/admin/owners": {"post"},
    "/api/v1/admin/owners/{credential_id}/revoke": {"post"},
    "/api/v1/scenes": {"get", "post"},
    "/api/v1/scenes/{scene_id}": {"get", "patch", "delete"},
    "/api/v1/deployments": {"get", "post"},
    "/api/v1/deployments/{deployment_id}/retry": {"post"},
    "/api/v1/sl/deployments/claim": {"post"},
    "/api/v1/sl/deployments/{deployment_id}/progress": {"post"},
    "/api/v1/scenes/{scene_id}/duplicate": {"post"},
    "/api/v1/scenes/{scene_id}/assets": {"get"},
    "/api/v1/scenes/{scene_id}/assets/integrity-audit": {"post"},
    "/api/v1/scenes/{scene_id}/assets/repair/{asset_path}": {"post"},
    "/api/v1/scenes/{scene_id}/glb": {"post"},
    "/api/v1/scenes/{scene_id}/terrain-water": {"post"},
    "/api/v1/scenes/{scene_id}/assets/{asset_path}": {"put"},
    "/api/v1/scenes/{scene_id}/revisions": {"get", "post"},
    "/api/v1/scenes/{scene_id}/revisions/{revision_number}": {"get"},
    "/api/v1/scenes/{scene_id}/revisions/{from_revision}/compare/{to_revision}": {"get"},
    "/api/v1/scenes/{scene_id}/revisions/{revision_number}/restore": {"post"},
    "/api/v1/gateways": {"get", "post"},
    "/api/v1/gateways/{gateway_id}/revoke": {"post"},
    "/api/v1/gateways/{gateway_id}/rotate": {"post"},
    "/api/v1/scenes/{scene_id}/pack": {"get"},
    "/api/v1/packs/import": {"post"},
    "/api/v1/bindings": {"get", "post"},
    "/api/v1/bindings/{binding_id}": {"patch", "delete"},
    "/api/v1/sl/region-presence": {"post"},
    "/api/v1/sl/region-scenes": {"get"},
    "/api/v1/preview/{ticket}": {"get"},
    "/api/v1/delivery/assets/{grant}": {"get"},
    "/api/health/live": {"get"},
    "/api/health/ready": {"get"},
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("openapi_json", type=Path)
    args = parser.parse_args()

    try:
        document = json.loads(args.openapi_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Cannot read OpenAPI JSON: {exc}", file=sys.stderr)
        return 2

    if not str(document.get("openapi", "")).startswith("3."):
        print("Expected an OpenAPI 3.x document", file=sys.stderr)
        return 1
    if document.get("info", {}).get("title") != "InRealm2 Cloud API":
        print("Unexpected OpenAPI API title", file=sys.stderr)
        return 1

    paths = document.get("paths", {})
    missing = []
    for path, methods in REQUIRED_OPERATIONS.items():
        actual = {method.lower() for method in paths.get(path, {})}
        for method in sorted(methods - actual):
            missing.append(f"{method.upper()} {path}")

    if missing:
        print("Required API operations missing from OpenAPI:", file=sys.stderr)
        for operation in missing:
            print(f"  - {operation}", file=sys.stderr)
        return 1

    schemes = document.get("components", {}).get("securitySchemes", {})
    for name, expected in REQUIRED_SECURITY_SCHEMES.items():
        actual = schemes.get(name, {})
        for key, value in expected.items():
            if actual.get(key) != value:
                print(
                    f"OpenAPI security scheme {name!r} must declare {key}={value!r}",
                    file=sys.stderr,
                )
                return 1

    schemas = document.get("components", {}).get("schemas", {})
    compare_schema = schemas.get("RevisionCompareOut", {})
    compare_properties = compare_schema.get("properties", {})
    required_compare_fields = {"scene_id", "from_revision", "to_revision", "manifest_changed_paths", "assets_added", "assets_removed", "assets_changed"}
    if not required_compare_fields.issubset(set(compare_properties)):
        print("RevisionCompareOut is missing required comparison fields", file=sys.stderr)
        return 1

    inventory_schema = schemas.get("SceneAssetInventoryOut", {})
    inventory_properties = inventory_schema.get("properties", {})
    required_inventory_fields = {
        "scene_id", "current_revision", "total_assets", "referenced_assets",
        "unreferenced_assets", "manifest_references",
        "manifest_missing_revision_links", "manifest_missing_metadata_assets",
        "manifest_validation_error", "assets",
    }
    if not required_inventory_fields.issubset(set(inventory_properties)):
        print("SceneAssetInventoryOut is missing Manifest reconciliation fields", file=sys.stderr)
        return 1
    inventory_asset_schema = schemas.get("SceneAssetOut", {})
    required_inventory_asset_fields = {
        "path", "sha256", "size_bytes", "media_type", "referenced_by_revisions",
        "referenced", "current_revision_referenced",
    }
    if not required_inventory_asset_fields.issubset(set(inventory_asset_schema.get("properties", {}))):
        print("SceneAssetOut is missing current revision reference fields", file=sys.stderr)
        return 1

    audit_schema = schemas.get("AssetIntegrityAuditOut", {})
    audit_fields = {
        "scene_id", "offset", "limit", "total_digests", "checked_count",
        "verified_count", "missing_count", "corrupt_count", "unavailable_count",
        "has_more", "read_only", "deletion_performed", "assets",
    }
    if not audit_fields.issubset(set(audit_schema.get("properties", {}))):
        print("AssetIntegrityAuditOut is missing bounded audit result fields", file=sys.stderr)
        return 1
    audit_item = schemas.get("AssetIntegrityAuditItem", {}).get("properties", {})
    if not {"sha256", "size_bytes", "paths", "referenced_by_revisions", "status"}.issubset(set(audit_item)):
        print("AssetIntegrityAuditItem is missing digest status fields", file=sys.stderr)
        return 1
    preview_schema = schemas.get("PreviewBootstrap", {})
    preview_assets = (
        preview_schema.get("properties", {})
        .get("assets", {})
        .get("items", {})
    )
    if preview_assets.get("$ref") != "#/components/schemas/AssetGrantOut":
        print(
            "PreviewBootstrap.assets must reference the typed AssetGrantOut schema",
            file=sys.stderr,
        )
        return 1

    asset_schema = schemas.get("AssetGrantOut", {})
    required_asset_fields = {"path", "sha256", "url", "media_type"}
    if not required_asset_fields.issubset(set(asset_schema.get("required", []))):
        print("AssetGrantOut is missing required asset delivery fields", file=sys.stderr)
        return 1
    asset_properties = asset_schema.get("properties", {})
    if asset_properties.get("sha256", {}).get("pattern") != "^[0-9a-f]{64}$":
        print("AssetGrantOut.sha256 must declare the 64-character lowercase hex pattern", file=sys.stderr)
        return 1

    required_error_responses = {
        ("POST", "/api/v1/admin/owners"): {"401", "503"},
        ("POST", "/api/v1/admin/owners/{credential_id}/revoke"): {"401", "404", "503"},
        ("POST", "/api/v1/scenes"): {"401"},
        ("GET", "/api/v1/scenes"): {"401"},
        ("GET", "/api/v1/scenes/{scene_id}"): {"401", "404"},
        ("PATCH", "/api/v1/scenes/{scene_id}"): {"401", "404"},
        ("DELETE", "/api/v1/scenes/{scene_id}"): {"401", "404", "409"},
        ("POST", "/api/v1/deployments"): {"401", "404", "422"},
        ("GET", "/api/v1/deployments"): {"401"},
        ("POST", "/api/v1/deployments/{deployment_id}/retry"): {"401", "404"},
        ("POST", "/api/v1/sl/deployments/claim"): {"401"},
        ("POST", "/api/v1/sl/deployments/{deployment_id}/progress"): {"401", "404"},
        ("POST", "/api/v1/scenes/{scene_id}/duplicate"): {"401", "404"},
        ("GET", "/api/v1/scenes/{scene_id}/assets"): {"401", "404"},
        ("POST", "/api/v1/scenes/{scene_id}/assets/integrity-audit"): {"401", "404", "429", "503"},
        ("POST", "/api/v1/scenes/{scene_id}/assets/repair/{asset_path}"): {"400", "401", "404", "413", "422", "429", "503"},
        ("POST", "/api/v1/scenes/{scene_id}/glb"): {"401", "404", "409", "413", "422", "503"},
        ("POST", "/api/v1/scenes/{scene_id}/terrain-water"): {"401", "404", "409", "422"},
        ("PUT", "/api/v1/scenes/{scene_id}/assets/{asset_path}"): {"400", "401", "404", "413", "503"},
        ("POST", "/api/v1/scenes/{scene_id}/revisions"): {"401", "404", "409", "422", "503"},
        ("GET", "/api/v1/scenes/{scene_id}/revisions"): {"401", "404"},
        ("GET", "/api/v1/scenes/{scene_id}/revisions/{revision_number}"): {"401", "404"},
        ("GET", "/api/v1/scenes/{scene_id}/revisions/{from_revision}/compare/{to_revision}"): {"401", "404", "422"},
        ("POST", "/api/v1/scenes/{scene_id}/revisions/{revision_number}/restore"): {"401", "404", "409", "422", "503"},
        ("POST", "/api/v1/gateways"): {"401"},
        ("GET", "/api/v1/gateways"): {"401"},
        ("POST", "/api/v1/gateways/{gateway_id}/revoke"): {"401", "404"},
        ("POST", "/api/v1/gateways/{gateway_id}/rotate"): {"401", "404"},
        ("GET", "/api/v1/scenes/{scene_id}/pack"): {"401", "404", "422", "503"},
        ("POST", "/api/v1/packs/import"): {"401", "413", "422", "503"},
        ("GET", "/api/v1/bindings"): {"401"},
        ("POST", "/api/v1/bindings"): {"401", "404"},
        ("PATCH", "/api/v1/bindings/{binding_id}"): {"401", "404"},
        ("DELETE", "/api/v1/bindings/{binding_id}"): {"401", "404"},
        ("POST", "/api/v1/sl/region-presence"): {"401", "404", "429", "503"},
        ("GET", "/api/v1/preview/{ticket}"): {"404"},
        ("GET", "/api/v1/delivery/assets/{grant}"): {"404"},
        ("GET", "/api/health/ready"): {"503"},
    }
    for (method, path), codes in required_error_responses.items():
        operation = paths.get(path, {}).get(method.lower(), {})
        responses = operation.get("responses", {})
        missing_codes = codes - set(responses)
        if missing_codes:
            print(
                f"OpenAPI is missing documented error responses for {method} {path}: "
                + ", ".join(sorted(missing_codes)),
                file=sys.stderr,
            )
            return 1
        if any(not responses[code].get("description") for code in codes):
            print(f"OpenAPI error response descriptions are empty for {method} {path}", file=sys.stderr)
            return 1

    for path, methods in REQUIRED_OPERATIONS.items():
        for method in methods:
            operation = paths[path][method]
            expected_security = None
            if path.startswith("/api/v1/admin/owners"):
                expected_security = PROVISIONING_SECURITY
            elif path.startswith("/api/v1/sl/"):
                expected_security = GATEWAY_SECURITY
            elif (
                path.startswith("/api/v1/scenes")
                or path.startswith("/api/v1/gateways")
                or path.startswith("/api/v1/bindings")
                or path.startswith("/api/v1/packs")
                or path.startswith("/api/v1/deployments")
            ):
                expected_security = OWNER_SECURITY

            if expected_security is not None and operation.get("security") != expected_security:
                print(
                    f"OpenAPI security requirements are incorrect for {method.upper()} {path}",
                    file=sys.stderr,
                )
                return 1

            auth_headers = {
                parameter.get("name", "").lower()
                for parameter in operation.get("parameters", [])
                if parameter.get("in") == "header"
            } & {
                "authorization",
                "x-api-key",
                "x-inrealm-provisioning-key",
                "x-inrealm-gateway",
            }
            if auth_headers:
                print(
                    f"Authentication headers must be represented as security schemes, not optional parameters: {method.upper()} {path}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"OpenAPI surface and auth check passed "
        f"({len(REQUIRED_OPERATIONS)} required paths, {len(REQUIRED_SECURITY_SCHEMES)} security schemes)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
