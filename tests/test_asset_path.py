from __future__ import annotations

import unittest

from fastapi import HTTPException

from backend.app.routers.scenes import _normalize_media_type, _validate_asset_path


class AssetPathValidationTests(unittest.TestCase):
    def test_accepts_nested_relative_asset_path(self) -> None:
        _validate_asset_path("assets/models/tree.glb")

    def test_normalizes_valid_media_type(self) -> None:
        self.assertEqual(_normalize_media_type("Model/GLB; charset=binary"), "model/glb")
        self.assertEqual(_normalize_media_type(None), "application/octet-stream")

    def test_rejects_malformed_media_types(self) -> None:
        for media_type in ("text/html\\nX-Evil: yes", "application", "/plain", "text/", "bad type/value"):
            with self.subTest(media_type=media_type):
                with self.assertRaises(HTTPException) as ctx:
                    _normalize_media_type(media_type)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_rejects_traversal_and_ambiguous_paths(self) -> None:
        for path in ("../secret", "assets/../secret", "/absolute/file", "a\\b", "a//b", "a/./b", ""):
            with self.subTest(path=path):
                with self.assertRaises(HTTPException) as ctx:
                    _validate_asset_path(path)
                self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
