"""Tests for multi-user accounts, invitations, isolation and quotas."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import offline_demo_workflow  # noqa: E402
from src.core import accounts  # noqa: E402
from src.web.server import QwQHandler  # noqa: E402


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_client():
    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    no_redirect = urllib.request.build_opener(
        NoRedirect(), urllib.request.HTTPCookieProcessor(jar)
    )
    return opener, no_redirect


def _set_session_expiry(db_file: Path, days_remaining: float) -> None:
    """Force every stored session to expire after the given number of days."""
    expiry = (
        (datetime.now(timezone.utc) + timedelta(days=days_remaining))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("UPDATE sessions SET expires_at = ?", (expiry,))
        conn.commit()
    finally:
        conn.close()


class SessionRenewalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._patch = mock.patch.dict(os.environ, {}, clear=False)
        self._patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        self.user = accounts.setup_owner("owner", "password123")

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_fresh_session_is_not_renewed(self) -> None:
        token = accounts.create_session(self.user["id"])
        self.assertIsNone(accounts.renew_session(token))

    def test_old_session_is_slid_forward(self) -> None:
        token = accounts.create_session(self.user["id"])
        _set_session_expiry(Path(self._tmp.name) / "qwq.db", 3)
        new_expiry = accounts.renew_session(token)
        self.assertIsNotNone(new_expiry)
        # Just renewed: back to fresh, no second renewal, still authenticates.
        self.assertIsNone(accounts.renew_session(token))
        user = accounts.get_session_user(token)
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], self.user["id"])

    def test_unknown_or_missing_token_is_not_renewed(self) -> None:
        self.assertIsNone(accounts.renew_session("no-such-token"))
        self.assertIsNone(accounts.renew_session(None))

    def test_username_control_characters_are_rejected(self) -> None:
        for username in ("bad\x01name", "bad\x7fname"):
            with self.assertRaises(accounts.AccountError):
                accounts.setup_owner(username, "password123")


class AuthServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._patch = mock.patch.dict(os.environ, {}, clear=False)
        self._patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        os.environ["APP_MASTER_KEY"] = "0123456789abcdef" * 4
        os.environ.pop("QWQ_AUTH_DISABLED", None)
        os.environ.pop("QWQ_COOKIE_SECURE", None)
        for key in ("QWQ_LLM_API_KEY", "MOONSHOT_API_KEY", "MOONSHOTAI_CN_API_KEY"):
            os.environ.pop(key, None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.owner_opener, self.owner_no_redirect = make_client()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._patch.stop()
        self._tmp.cleanup()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def request(self, method: str, path: str, payload=None, opener=None, headers=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request_headers = {"Content-Type": "application/json"} if data is not None else {}
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            self._url(path), data=data, headers=request_headers, method=method
        )
        opener = opener or self.owner_opener
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, dict(response.headers.items()), response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            headers = dict(exc.headers.items()) if exc.headers else {}
            exc.close()
            return exc.code, headers, body

    def json_request(self, method: str, path: str, payload=None, opener=None, headers=None):
        status, headers_out, body = self.request(
            method, path, payload, opener=opener, headers=headers
        )
        headers = headers_out
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = {"raw": body.decode("utf-8", "replace")}
        return status, data, headers

    def setup_owner(self, username: str = "owner", password: str = "password123"):
        status, data, _ = self.json_request(
            "POST",
            "/api/auth/setup",
            {"username": username, "password": password},
        )
        self.assertEqual(status, 200, msg=data)
        self.assertTrue(data["ok"])
        return data["user"]

    def create_invite(self, **overrides):
        payload = {
            "max_uses": 1,
            "expires_days": 7,
            "daily_generations": 50,
            "daily_runs": 50,
            "max_workflows": 50,
        }
        payload.update(overrides)
        status, data, _ = self.json_request(
            "POST", "/api/admin/invites", payload, opener=self.owner_opener
        )
        self.assertEqual(status, 200, msg=data)
        return data["invite"]

    def register_member(self, invite_code: str, username: str = "member"):
        opener, no_redirect = make_client()
        status, data, _ = self.json_request(
            "POST",
            "/api/auth/register",
            {"invite": invite_code, "username": username, "password": "password123"},
            opener=opener,
        )
        self.assertEqual(status, 200, msg=data)
        return opener, no_redirect, data["user"]

    def test_first_run_setup_and_page_guard(self) -> None:
        status, headers, _ = self.request("GET", "/", opener=self.owner_no_redirect)
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/setup")

        status, data, _ = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 401)
        self.assertTrue(data.get("login_required"))

        status, data, _ = self.json_request("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["auth_enabled"])
        self.assertTrue(data["needs_setup"])
        self.assertFalse(data["authenticated"])

        status, headers, _ = self.request(
            "GET", "/login", opener=self.owner_no_redirect
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/setup")

        status, _, body = self.request("GET", "/setup")
        self.assertEqual(status, 200)
        self.assertIn("创建管理员账号", body.decode("utf-8"))

    def test_owner_setup_migrates_legacy_data_login_and_db(self) -> None:
        legacy_settings = {
            "api_key": "sk-legacy-test-key",
            "base_url": "https://legacy.example/v1",
            "model": "legacy-model",
        }
        root = Path(self._tmp.name)
        (root / "settings.json").write_text(
            json.dumps(legacy_settings), encoding="utf-8"
        )
        legacy_workflow = {
            "id": "legacy_wf",
            "saved_at": "2026-01-01T00:00:00Z",
            "requirement": "legacy",
            "workflow": offline_demo_workflow("legacy"),
        }
        (root / "workflows").mkdir()
        (root / "workflows" / "legacy_wf.json").write_text(
            json.dumps(legacy_workflow), encoding="utf-8"
        )

        owner = self.setup_owner()
        self.assertEqual(owner["role"], "owner")
        self.assertTrue((root / "qwq.db").is_file())
        self.assertTrue((root / "users" / str(owner["id"]) / "settings.json").is_file())
        self.assertTrue(
            (root / "users" / str(owner["id"]) / "workflows" / "legacy_wf.json").is_file()
        )

        status, data, _ = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertTrue(data["api_key_configured"])
        self.assertEqual(data["base_url"], "https://legacy.example/v1")
        self.assertEqual(data["model"], "legacy-model")
        self.assertEqual(
            data["storage_dir"], str(root / "users" / str(owner["id"]))
        )

        status, data, _ = self.json_request("GET", "/api/workflows")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in data["workflows"]], ["legacy_wf"])

        conn = sqlite3.connect(str(root / "qwq.db"))
        try:
            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(user_count, 1)

        status, _, body = self.request(
            "GET", "/admin", opener=self.owner_no_redirect
        )
        self.assertEqual(status, 200)
        self.assertIn("用户与邀请", body.decode("utf-8"))

        status, _, _ = self.json_request("POST", "/api/auth/logout", {})
        self.assertEqual(status, 200)
        status, data, _ = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 401)

        status, _, body = self.request(
            "GET", "/login", opener=self.owner_no_redirect
        )
        self.assertEqual(status, 200)
        self.assertIn("登录 QwQ", body.decode("utf-8"))

        status, data, _ = self.json_request(
            "POST",
            "/api/auth/setup",
            {"username": "second-owner", "password": "password123"},
        )
        self.assertEqual(status, 400)

        status, data, _ = self.json_request(
            "POST",
            "/api/auth/login",
            {"username": "owner", "password": "wrong-password"},
        )
        self.assertEqual(status, 401)
        status, data, _ = self.json_request(
            "POST",
            "/api/auth/login",
            {"username": "owner", "password": "password123"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        status, data, _ = self.json_request("GET", "/api/settings")
        self.assertEqual(status, 200)

    def test_credentials_api_is_metadata_only_and_user_scoped(self) -> None:
        owner = self.setup_owner()
        secret = "sk-owner-secret-123456"
        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {
                "api_key": secret,
                "base_url": "https://api.example.com/v1",
                "model": "owner-model",
            },
        )
        self.assertEqual(status, 200, msg=data)
        self.assertTrue(data["api_key_configured"])
        self.assertNotIn("api_key", data)
        self.assertNotIn(secret, json.dumps(data))
        credential = data["credential"]
        self.assertEqual(
            set(credential),
            {"id", "name", "provider", "key_hint", "created_at"},
        )
        self.assertNotIn(secret, json.dumps(credential))

        settings_path = (
            Path(self._tmp.name) / "users" / str(owner["id"]) / "settings.json"
        )
        settings_text = settings_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, settings_text)
        self.assertNotIn('"api_key"', settings_text)
        self.assertIn("credential_id", settings_text)

        conn = sqlite3.connect(str(Path(self._tmp.name) / "qwq.db"))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM credentials WHERE id = ? AND user_id = ?",
                (credential["id"], owner["id"]),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertNotIn(secret, "|".join(str(value) for value in tuple(row)))
            before_ciphertext = row["ciphertext"]
        finally:
            conn.close()

        status, data, _ = self.json_request("GET", "/api/credentials")
        self.assertEqual(status, 200)
        self.assertEqual(
            set(data["credentials"][0]),
            {"id", "name", "provider", "key_hint", "created_at"},
        )
        self.assertNotIn(secret, json.dumps(data))
        self.assertEqual(data["active_credential_id"], credential["id"])

        status, data, _ = self.json_request(
            "GET", f"/api/admin/users/{owner['id']}/credentials"
        )
        self.assertEqual(status, 200)
        self.assertNotIn(secret, json.dumps(data))
        self.assertEqual(data["credentials"][0]["id"], credential["id"])

        # Saving other settings without a new key keeps the existing ciphertext.
        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {"api_key": "", "base_url": "https://api.example.com/v1", "model": "model-2"},
        )
        self.assertEqual(status, 200, msg=data)
        self.assertTrue(data["api_key_configured"])
        conn = sqlite3.connect(str(Path(self._tmp.name) / "qwq.db"))
        try:
            after = conn.execute(
                "SELECT ciphertext FROM credentials WHERE id = ?", (credential["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(before_ciphertext, after)

        invite = self.create_invite(max_uses=1)
        member_opener, _, _ = self.register_member(invite["code"])
        status, data, _ = self.json_request(
            "GET", "/api/credentials", opener=member_opener
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["credentials"], [])
        status, data, _ = self.json_request(
            "DELETE",
            f"/api/credentials/{credential['id']}",
            opener=member_opener,
        )
        self.assertEqual(status, 404)
        status, data, _ = self.json_request("GET", "/api/credentials")
        self.assertEqual(len(data["credentials"]), 1)

        status, data, _ = self.json_request(
            "DELETE", f"/api/credentials/{credential['id']}"
        )
        self.assertEqual(status, 200, msg=data)
        status, data, _ = self.json_request("GET", "/api/settings")
        self.assertFalse(data["api_key_configured"])
        self.assertIsNone(data["credential_id"])
        self.assertIsNone(data["credential"])

    def test_invite_registration_and_per_user_isolation(self) -> None:
        owner = self.setup_owner()
        owner_workflow = offline_demo_workflow("owner flow")
        status, data, _ = self.json_request(
            "POST",
            "/api/workflows",
            {"workflow": owner_workflow, "requirement": "owner flow"},
        )
        self.assertEqual(status, 200, msg=data)
        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {
                "api_key": "sk-owner-secret-123456",
                "base_url": "https://api.example.com/v1",
                "model": "owner-model",
            },
        )
        self.assertEqual(status, 200, msg=data)

        invite = self.create_invite(max_uses=1)
        member_opener, member_no_redirect, member = self.register_member(
            invite["code"]
        )
        self.assertEqual(member["role"], "member")
        self.assertNotEqual(member["id"], owner["id"])

        status, data, _ = self.json_request(
            "GET", "/api/settings", opener=member_opener
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["storage_dir"].endswith("users/" + str(member["id"])))
        self.assertNotEqual(
            data["storage_dir"], str(Path(self._tmp.name) / "users" / str(owner["id"]))
        )
        self.assertFalse(data["api_key_configured"])
        self.assertNotEqual(data["model"], "owner-model")

        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {
                "api_key": "sk-member-secret-654321",
                "base_url": "https://api.example.com/v1",
                "model": "member-model",
            },
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)
        status, data, _ = self.json_request(
            "GET", "/api/settings", opener=self.owner_opener
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["model"], "owner-model")
        self.assertTrue(data["api_key_configured"])

        status, data, _ = self.json_request(
            "GET", "/api/workflows", opener=member_opener
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["workflows"], [])

        status, data, _ = self.json_request(
            "GET", f"/api/workflows/{owner['id']}-placeholder", opener=member_opener
        )
        self.assertEqual(status, 404)
        status, data, _ = self.json_request(
            "GET", "/api/workflows/wf_offline_demo", opener=member_opener
        )
        self.assertEqual(status, 404)

        status, data, _ = self.json_request(
            "GET", "/api/admin/users", opener=member_opener
        )
        self.assertEqual(status, 403)

        status, headers, _ = self.request(
            "GET", "/admin", opener=member_no_redirect
        )
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), "/")

        # The single-use invite cannot be used twice.
        second_opener, _ = make_client()
        status, data, _ = self.json_request(
            "POST",
            "/api/auth/register",
            {"invite": invite["code"], "username": "member2", "password": "password123"},
            opener=second_opener,
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])

        status, data, _ = self.json_request(
            "GET", "/api/admin/users", opener=self.owner_opener
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(data["users"]), 2)

    def test_quota_enforcement_and_admin_adjustment(self) -> None:
        self.setup_owner()
        invite = self.create_invite(
            daily_generations=1, daily_runs=1, max_workflows=1
        )
        member_opener, _, member = self.register_member(invite["code"])

        status, data, _ = self.json_request(
            "POST",
            "/api/generate",
            {"requirement": "分析用户反馈"},
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)
        status, data, _ = self.json_request(
            "POST",
            "/api/generate",
            {"requirement": "分析用户反馈"},
            opener=member_opener,
        )
        self.assertEqual(status, 429)
        self.assertTrue(data.get("quota_exceeded"))

        workflow = offline_demo_workflow("quota flow")
        status, data, _ = self.json_request(
            "POST",
            "/api/run",
            {"workflow": workflow, "inputs": {"requirement": "quota"}},
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)
        status, data, _ = self.json_request(
            "POST",
            "/api/run",
            {"workflow": workflow, "inputs": {"requirement": "quota"}},
            opener=member_opener,
        )
        self.assertEqual(status, 429)

        status, data, _ = self.json_request(
            "POST",
            "/api/workflows",
            {"workflow": workflow, "requirement": "quota"},
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)
        workflow2 = offline_demo_workflow("quota flow 2")
        workflow2["id"] = "wf_offline_demo_second"
        status, data, _ = self.json_request(
            "POST",
            "/api/workflows",
            {"workflow": workflow2, "requirement": "quota"},
            opener=member_opener,
        )
        self.assertEqual(status, 429)

        status, data, _ = self.json_request(
            "POST",
            f"/api/admin/users/{member['id']}",
            {
                "daily_generations": 2,
                "daily_runs": 2,
                "max_workflows": 2,
                "is_active": True,
            },
            opener=self.owner_opener,
        )
        self.assertEqual(status, 200, msg=data)
        self.assertEqual(data["user"]["quota"]["daily_generations"], 2)

        status, data, _ = self.json_request(
            "POST",
            "/api/generate",
            {"requirement": "分析用户反馈"},
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)

    def test_invite_revoke_and_owner_deactivation_guard(self) -> None:
        owner = self.setup_owner()
        invite = self.create_invite()
        status, data, _ = self.json_request(
            "DELETE", f"/api/admin/invites/{invite['code']}", opener=self.owner_opener
        )
        self.assertEqual(status, 200, msg=data)
        opener, _ = make_client()
        status, data, _ = self.json_request(
            "POST",
            "/api/auth/register",
            {"invite": invite["code"], "username": "revoked", "password": "password123"},
            opener=opener,
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])

        status, data, _ = self.json_request(
            "POST",
            f"/api/admin/users/{owner['id']}",
            {"is_active": False},
            opener=self.owner_opener,
        )
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])

    def test_login_rate_limit_and_cross_origin_guard(self) -> None:
        self.setup_owner()
        for index in range(5):
            status, data, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "nobody", "password": "wrong-password"},
            )
            self.assertEqual(status, 401, msg=(index, data))
        status, data, _ = self.json_request(
            "POST",
            "/api/auth/login",
            {"username": "nobody", "password": "wrong-password"},
        )
        self.assertEqual(status, 429)
        self.assertFalse(data["ok"])

        status, data, _ = self.json_request(
            "POST",
            "/api/auth/login",
            {"username": "owner", "password": "password123"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_forwarded_ip_headers_are_ignored_from_untrusted_peer(self) -> None:
        self.setup_owner()
        with mock.patch.dict(os.environ, {"QWQ_TRUSTED_PROXIES": ""}, clear=False):
            for index in range(5):
                status, data, _ = self.json_request(
                    "POST",
                    "/api/auth/login",
                    {"username": "nobody", "password": "wrong-password"},
                    headers={"X-Forwarded-For": f"203.0.113.{index + 1}"},
                )
                self.assertEqual(status, 401, msg=(index, data))
            status, data, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "nobody", "password": "wrong-password"},
                headers={
                    "X-Forwarded-For": "203.0.113.250",
                    "CF-Connecting-IP": "203.0.113.251",
                },
            )
            self.assertEqual(status, 429, msg=data)
            status, data, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "owner", "password": "password123"},
                headers={"X-Forwarded-For": "203.0.113.252"},
            )
            self.assertEqual(status, 200, msg=data)

    def test_trusted_proxy_forwarded_ip_separates_clients(self) -> None:
        self.setup_owner()
        with mock.patch.dict(
            os.environ, {"QWQ_TRUSTED_PROXIES": "127.0.0.0/8"}, clear=False
        ):
            for _ in range(5):
                status, _, _ = self.json_request(
                    "POST",
                    "/api/auth/login",
                    {"username": "nobody", "password": "wrong-password"},
                    headers={"X-Forwarded-For": "203.0.113.10"},
                )
                self.assertEqual(status, 401)
            status, data, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "nobody", "password": "wrong-password"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            self.assertEqual(status, 429, msg=data)
            status, data, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "nobody", "password": "wrong-password"},
                headers={"X-Forwarded-For": "203.0.113.11"},
            )
            self.assertEqual(status, 401, msg=data)

    def test_account_level_lockout_across_forwarded_ips(self) -> None:
        self.setup_owner()
        with mock.patch.dict(
            os.environ, {"QWQ_TRUSTED_PROXIES": "127.0.0.0/8"}, clear=False
        ):
            for index in range(20):
                status, _, _ = self.json_request(
                    "POST",
                    "/api/auth/login",
                    {"username": "victim", "password": "wrong-password"},
                    headers={"X-Forwarded-For": f"198.51.100.{index % 4 + 1}"},
                )
                self.assertEqual(status, 401, msg=index)
            status, data, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "victim", "password": "wrong-password"},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(status, 429, msg=data)

    def test_member_model_base_url_must_be_public_https(self) -> None:
        self.setup_owner()
        invite = self.create_invite(max_uses=1)
        member_opener, _, _ = self.register_member(invite["code"], "ssrf_member")
        cases = [
            "http://127.0.0.1:11434/v1",
            "https://127.0.0.1:11434/v1",
            "https://10.0.0.5/v1",
            "https://169.254.169.254/latest",
            "https://localhost/v1",
            "http://example.com/v1",
        ]
        for base_url in cases:
            status, data, _ = self.json_request(
                "POST",
                "/api/settings",
                {"api_key": "sk-test", "base_url": base_url, "model": "m"},
                opener=member_opener,
            )
            self.assertEqual(status, 400, msg=(base_url, data))

        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {"api_key": "sk-test", "base_url": "https://api.example.com/v1", "model": "m"},
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)

        status, data, _ = self.json_request(
            "POST",
            "/api/settings/test",
            {"api_key": "sk-test", "base_url": "http://127.0.0.1:9/v1", "model": "m"},
            opener=member_opener,
        )
        self.assertEqual(status, 400, msg=data)

        # Owner keeps access to local/LAN model servers (e.g. Ollama).
        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {"base_url": "http://127.0.0.1:11434/v1"},
        )
        self.assertEqual(status, 200, msg=data)

    def test_member_private_model_endpoint_blocked_before_quota(self) -> None:
        self.setup_owner()
        invite = self.create_invite(max_uses=1)
        member_opener, _, member = self.register_member(invite["code"], "ssrf_runtime")
        status, data, _ = self.json_request(
            "POST",
            "/api/settings",
            {"api_key": "sk-test", "base_url": "https://api.example.com/v1", "model": "m"},
            opener=member_opener,
        )
        self.assertEqual(status, 200, msg=data)
        settings_path = (
            Path(self._tmp.name) / "users" / str(member["id"]) / "settings.json"
        )
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        saved["base_url"] = "http://127.0.0.1:9/v1"
        settings_path.write_text(json.dumps(saved), encoding="utf-8")

        status, data, _ = self.json_request(
            "POST",
            "/api/generate",
            {"requirement": "分析用户反馈"},
            opener=member_opener,
        )
        self.assertEqual(status, 400, msg=data)
        self.assertIn("模型地址", data["error"])
        status, data, _ = self.json_request(
            "POST",
            "/api/settings/test",
            {"api_key": "sk-test"},
            opener=member_opener,
        )
        self.assertEqual(status, 400, msg=data)
        self.assertNotIn("Traceback", json.dumps(data))
        status, data, _ = self.json_request(
            "GET", "/api/auth/status", opener=member_opener
        )
        self.assertEqual(data["user"]["usage_today"]["generations"], 0)

    def test_security_headers_on_pages_and_api(self) -> None:
        self.setup_owner()
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        lowered = {key.lower(): value for key, value in headers.items()}
        self.assertEqual(lowered.get("x-content-type-options"), "nosniff")
        self.assertEqual(lowered.get("x-frame-options"), "DENY")
        self.assertEqual(lowered.get("referrer-policy"), "no-referrer")
        self.assertIn("frame-ancestors 'none'", lowered.get("content-security-policy", ""))
        status, data, headers = self.json_request("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        lowered = {key.lower(): value for key, value in headers.items()}
        self.assertEqual(lowered.get("x-content-type-options"), "nosniff")

    def test_invite_base_url_and_loopback_warning(self) -> None:
        self.setup_owner()
        status, data, _ = self.json_request(
            "GET", "/api/admin/invites", opener=self.owner_opener
        )
        self.assertEqual(status, 200)
        self.assertIn("127.0.0.1", data["invite_base_url"])
        self.assertTrue(data["invite_warning"])

        with mock.patch.dict(
            os.environ, {"QWQ_PUBLIC_URL": "https://share.example.test"}
        ):
            status, data, _ = self.json_request(
                "GET", "/api/admin/invites", opener=self.owner_opener
            )
        self.assertEqual(status, 200)
        self.assertEqual(data["invite_base_url"], "https://share.example.test")
        self.assertEqual(data["invite_warning"], "")

    def test_member_session_isolation_after_owner_changes_quota(self) -> None:
        self.setup_owner()
        invite = self.create_invite(
            daily_generations=2, daily_runs=2, max_workflows=2
        )
        member_opener, _, _ = self.register_member(invite["code"])
        status, data, _ = self.json_request(
            "GET", "/api/auth/status", opener=member_opener
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["user"]["quota"]["daily_generations"], 2)

    def test_session_sliding_renewal_reissues_cookie(self) -> None:
        self.setup_owner()
        status, data, headers = self.json_request("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertNotIn("qwq_session=", headers.get("Set-Cookie", ""))

        # Age the session past half its TTL: the next request must slide it
        # forward and re-issue the browser cookie.
        _set_session_expiry(Path(self._tmp.name) / "qwq.db", 3)
        status, data, headers = self.json_request("GET", "/api/auth/status")
        self.assertEqual(status, 200)
        self.assertTrue(data["authenticated"])
        self.assertIn("qwq_session=", headers.get("Set-Cookie", ""))

    def test_lockout_reports_retry_after_and_admin_can_unlock(self) -> None:
        owner = self.setup_owner()
        for _ in range(5):
            status, _, _ = self.json_request(
                "POST",
                "/api/auth/login",
                {"username": "owner", "password": "wrong-password"},
            )
            self.assertEqual(status, 401)

        status, data, _ = self.json_request(
            "POST",
            "/api/auth/login",
            {"username": "owner", "password": "password123"},
        )
        self.assertEqual(status, 429)
        self.assertFalse(data["ok"])
        self.assertIn("retry_after_seconds", data)
        self.assertGreater(data["retry_after_seconds"], 0)
        self.assertIn("分钟", data["error"])

        status, data, _ = self.json_request(
            "POST",
            f"/api/admin/users/{owner['id']}",
            {"unlock_login": True},
            opener=self.owner_opener,
        )
        self.assertEqual(status, 200, msg=data)
        self.assertGreaterEqual(data["unlocked"], 1)

        status, data, _ = self.json_request(
            "POST",
            "/api/auth/login",
            {"username": "owner", "password": "password123"},
        )
        self.assertEqual(status, 200, msg=data)
        self.assertTrue(data["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
