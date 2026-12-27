"""Tests for encrypted API credentials and plaintext-key migration."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core import accounts, credentials, storage  # noqa: E402
from src.core.redaction import redact_payload, redact_text  # noqa: E402

TEST_MASTER_KEY = "0123456789abcdef" * 4  # 32 bytes, hex encoding
TEST_MASTER_KEY_2 = "fedcba9876543210" * 4


class CredentialStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._patch = mock.patch.dict(os.environ, {}, clear=False)
        self._patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        os.environ["APP_MASTER_KEY"] = TEST_MASTER_KEY
        self.owner = accounts.setup_owner("owner", "password123")
        self.member = accounts.register_with_invite(
            accounts.create_invite(self.owner["id"])["code"], "member", "password123"
        )

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def _db(self):
        conn = sqlite3.connect(str(Path(self._tmp.name) / "qwq.db"))
        conn.row_factory = sqlite3.Row
        return conn

    def test_secret_is_encrypted_and_metadata_is_minimal(self) -> None:
        secret = "sk-live-super-secret-123456"
        meta = credentials.create_credential(
            self.owner["id"], secret, provider="deepseek", name="DeepSeek API Key"
        )
        self.assertEqual(
            set(meta), {"id", "name", "provider", "key_hint", "created_at"}
        )
        self.assertNotIn("full_secret", meta)
        self.assertNotIn(secret, json.dumps(meta))
        self.assertTrue(meta["key_hint"].startswith("sk-"))
        self.assertTrue(meta["key_hint"].endswith("3456"))
        self.assertNotEqual(meta["key_hint"], secret)

        conn = self._db()
        try:
            row = conn.execute("SELECT * FROM credentials WHERE id = ?", (meta["id"],)).fetchone()
            self.assertIsNotNone(row)
            raw = "|".join(str(value) for value in tuple(row))
            self.assertNotIn(secret, raw)
            for field in ("ciphertext", "iv", "auth_tag", "wrapped_dek", "wrapped_dek_iv", "wrapped_dek_tag"):
                self.assertTrue(row[field], field)
        finally:
            conn.close()
        self.assertEqual(credentials.get_credential_secret(self.owner["id"], meta["id"]), secret)

    def test_user_isolation_for_read_update_and_delete(self) -> None:
        meta = credentials.create_credential(self.owner["id"], "sk-owner-secret-123456")
        self.assertIsNone(credentials.get_credential_secret(self.member["id"], meta["id"]))
        self.assertIsNone(credentials.update_credential(self.member["id"], meta["id"], api_key="sk-other-123456"))
        self.assertFalse(credentials.delete_credential(self.member["id"], meta["id"]))
        self.assertEqual(credentials.list_credentials(self.member["id"]), [])
        self.assertEqual(credentials.get_credential_secret(self.owner["id"], meta["id"]), "sk-owner-secret-123456")

    def test_empty_key_keeps_ciphertext_and_new_key_rotates_it(self) -> None:
        meta = credentials.create_credential(self.owner["id"], "sk-old-secret-123456")
        conn = self._db()
        before = dict(conn.execute("SELECT * FROM credentials WHERE id = ?", (meta["id"],)).fetchone())
        conn.close()
        updated = credentials.update_credential(
            self.owner["id"], meta["id"], api_key="", provider="deepseek"
        )
        self.assertIsNotNone(updated)
        conn = self._db()
        after = dict(conn.execute("SELECT * FROM credentials WHERE id = ?", (meta["id"],)).fetchone())
        conn.close()
        self.assertEqual(before["ciphertext"], after["ciphertext"])
        self.assertEqual(before["iv"], after["iv"])
        self.assertEqual(before["auth_tag"], after["auth_tag"])
        self.assertEqual(updated["provider"], "deepseek")
        self.assertEqual(credentials.get_credential_secret(self.owner["id"], meta["id"]), "sk-old-secret-123456")

        credentials.update_credential(self.owner["id"], meta["id"], api_key="sk-new-secret-654321")
        conn = self._db()
        rotated = dict(conn.execute("SELECT * FROM credentials WHERE id = ?", (meta["id"],)).fetchone())
        conn.close()
        self.assertNotEqual(before["ciphertext"], rotated["ciphertext"])
        self.assertNotEqual(before["wrapped_dek"], rotated["wrapped_dek"])
        self.assertEqual(credentials.get_credential_secret(self.owner["id"], meta["id"]), "sk-new-secret-654321")

    def test_wrong_master_key_cannot_decrypt(self) -> None:
        meta = credentials.create_credential(self.owner["id"], "sk-owner-secret-123456")
        with mock.patch.dict(os.environ, {"APP_MASTER_KEY": TEST_MASTER_KEY_2}):
            with self.assertRaises(credentials.CredentialError):
                credentials.get_credential_secret(self.owner["id"], meta["id"])

    def test_missing_master_key_auto_generates_and_reuses_file(self) -> None:
        with mock.patch.dict(os.environ, {"APP_MASTER_KEY": ""}):
            meta = credentials.create_credential(self.owner["id"], "sk-owner-secret-123456")
            self.assertEqual(
                credentials.get_credential_secret(self.owner["id"], meta["id"]),
                "sk-owner-secret-123456",
            )
            key_file = Path(self._tmp.name) / "app_master_key"
            self.assertTrue(key_file.is_file())
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
            first_key = credentials.load_master_key()

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("APP_MASTER_KEY", None)
            self.assertEqual(credentials.load_master_key(), first_key)
            self.assertEqual(
                credentials.get_credential_secret(self.owner["id"], meta["id"]),
                "sk-owner-secret-123456",
            )

    def test_env_master_key_overrides_file_and_invalid_env_raises(self) -> None:
        key_file = Path(self._tmp.name) / "app_master_key"
        other_key = base64.b64encode(b"k" * 32).decode("ascii")
        key_file.write_text(other_key, encoding="utf-8")
        with mock.patch.dict(os.environ, {"APP_MASTER_KEY": TEST_MASTER_KEY}):
            self.assertEqual(
                credentials.load_master_key(), credentials._decode_master_key(TEST_MASTER_KEY)
            )
        with mock.patch.dict(os.environ, {"APP_MASTER_KEY": "not-a-valid-key!!!"}):
            with self.assertRaises(credentials.CredentialError):
                credentials.load_master_key()

    def test_migrates_plaintext_user_and_root_settings(self) -> None:
        # Legacy root settings (pre multi-user) and the owner's copied settings.
        root = Path(self._tmp.name)
        legacy = {
            "api_key": "sk-legacy-owner-secret-123456",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
        }
        (root / "settings.json").write_text(json.dumps(legacy), encoding="utf-8")
        owner_settings = root / "users" / str(self.owner["id"]) / "settings.json"
        owner_settings.parent.mkdir(parents=True, exist_ok=True)
        owner_settings.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertTrue(credentials.migrate_user_plaintext_settings(self.owner["id"]))
        self.assertTrue(credentials.migrate_root_plaintext_settings(self.owner["id"]))
        migrated = storage.load_user_settings(self.owner["id"])
        self.assertNotIn("api_key", migrated)
        self.assertTrue(migrated["credential_id"])
        self.assertEqual(
            credentials.get_credential_secret(self.owner["id"], migrated["credential_id"]),
            "sk-legacy-owner-secret-123456",
        )
        root_after = json.loads((root / "settings.json").read_text(encoding="utf-8"))
        self.assertNotIn("api_key", root_after)
        # Migration is idempotent and does not create another credential.
        self.assertFalse(credentials.migrate_user_plaintext_settings(self.owner["id"]))
        self.assertEqual(credentials.count_credentials(self.owner["id"]), 1)


class NoCredentialLeakTest(unittest.TestCase):
    def setUp(self) -> None:
        self._patch = mock.patch.dict(os.environ, {}, clear=False)
        self._patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        os.environ["APP_MASTER_KEY"] = TEST_MASTER_KEY

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_redaction_masks_keys_but_keeps_hints(self) -> None:
        text = redact_text(
            "Authorization: Bearer abcdef123456 api_key=sk-owner-secret-123456 "
            "sk-owner-secret-123456"
        )
        self.assertNotIn("abcdef123456", text)
        self.assertNotIn("sk-owner-secret-123456", text)
        self.assertNotIn("sk-owner-secret-123456", json.dumps(text))
        payload = redact_payload(
            {"api_key": "sk-owner-secret-123456", "key_hint": "sk-…3456"}
        )
        self.assertEqual(payload["api_key"], "***")
        self.assertEqual(payload["key_hint"], "sk-…3456")

    def test_workflow_json_has_no_key_fields(self) -> None:
        # The IR validator should not accept a raw API key as a credential.
        from src.agents.workflow_ir_agent import offline_demo_workflow

        workflow = offline_demo_workflow("no secrets")
        raw = json.dumps(workflow, ensure_ascii=False)
        self.assertNotIn("api_key", raw)
        self.assertNotIn("sk-", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
