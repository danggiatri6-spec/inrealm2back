from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app import storage


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, Metadata):
        self.objects[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "HeadObject")
        return {}


class ContentAddressedStorageTests(unittest.TestCase):
    def test_local_round_trip_and_digest_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(storage, "STORAGE_BACKEND", "local"), patch.object(
                storage, "STORAGE_DIR", Path(tmp)
            ):
                data = b"inrealm2 asset test"
                digest = storage.put_bytes(data)
                self.assertEqual(storage.get_bytes(digest), data)
                self.assertTrue(storage.exists(digest))
                self.assertIsNone(storage.get_bytes("0" * 64))
                with self.assertRaises(ValueError):
                    storage.get_bytes("../not-a-digest")

    def test_local_read_rejects_corrupted_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(storage, "STORAGE_BACKEND", "local"), patch.object(
                storage, "STORAGE_DIR", Path(tmp)
            ):
                data = b"original asset"
                digest = storage.put_bytes(data)
                storage.storage_path(digest).write_bytes(b"tampered asset")
                with self.assertRaisesRegex(ValueError, "SHA-256 integrity"):
                    storage.get_bytes(digest)

    def test_local_reupload_repairs_corrupted_content_addressed_blob(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(storage, "STORAGE_BACKEND", "local"), patch.object(
                storage, "STORAGE_DIR", Path(tmp)
            ):
                data = b"known good content"
                digest = storage.put_bytes(data)
                storage.storage_path(digest).write_bytes(b"corrupted")
                self.assertEqual(storage.put_bytes(data), digest)
                self.assertEqual(storage.get_bytes(digest), data)


    def test_local_write_failure_never_leaves_partial_destination_or_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(storage, "STORAGE_BACKEND", "local"), patch.object(
                storage, "STORAGE_DIR", Path(tmp)
            ), patch.object(storage.os, "replace", side_effect=OSError("simulated disk failure")):
                data = b"atomic write test"
                digest = storage.sha256_bytes(data)
                with self.assertRaisesRegex(OSError, "simulated disk failure"):
                    storage.put_bytes(data)
                destination = storage.storage_path(digest)
                self.assertFalse(destination.exists())
                self.assertEqual(list(destination.parent.glob("*.tmp")), [])


    def test_s3_round_trip_uses_content_addressed_key(self) -> None:
        fake = FakeS3()
        with patch.object(storage, "STORAGE_BACKEND", "s3"), patch.object(
            storage, "S3_BUCKET", "private-test-bucket"
        ), patch.object(storage, "_get_s3_client", return_value=fake):
            data = b"private cloud object"
            digest = storage.put_bytes(data)
            key = storage.storage_key(digest)
            self.assertIn(("private-test-bucket", key), fake.objects)
            self.assertTrue(storage.exists(digest))
            self.assertEqual(storage.get_bytes(digest), data)


if __name__ == "__main__":
    unittest.main()
