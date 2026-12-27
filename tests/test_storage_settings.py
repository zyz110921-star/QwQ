"""Tests for local settings/workflow persistence and the new HTTP endpoints."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import (  # noqa: E402
    agent_from_env,
    llm_env_settings,
    offline_demo_workflow,
    public_llm_settings,
)
from src.core import storage  # noqa: E402
from src.web.server import QwQHandler  # noqa: E402

_ENV_KEYS = ("QWQ_LLM_API_KEY", "MOONSHOT_API_KEY", "MOONSHOTAI_CN_API_KEY")


class StorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._patch = mock.patch.dict(os.environ, {}, clear=False)
        self._patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        os.environ["QWQ_AUTH_DISABLED"] = "1"
        for key in _ENV_KEYS:
            os.environ.pop(key, None)

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_save_load_list_delete_workflow(self) -> None:
        workflow = offline_demo_workflow("测试")
        metadata = storage.save_workflow(workflow, "测试需求")
        self.assertEqual(metadata["name"], workflow["name"])
        self.assertEqual(metadata["node_count"], len(workflow["nodes"]))
        self.assertEqual(metadata["requirement"], "测试需求")

        path = storage.workflows_dir() / f"{metadata['id']}.json"
        self.assertTrue(path.is_file())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)

        items = storage.list_saved_workflows()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], metadata["id"])

        record = storage.load_saved_workflow(metadata["id"])
        self.assertEqual(record["workflow"], workflow)
        self.assertIsNone(storage.load_saved_workflow("../settings"))

        self.assertTrue(storage.delete_saved_workflow(metadata["id"]))
        self.assertIsNone(storage.load_saved_workflow(metadata["id"]))
        self.assertFalse(storage.delete_saved_workflow(metadata["id"]))

    def test_invalid_workflow_rejected(self) -> None:
        with self.assertRaises(ValueError):
            storage.save_workflow({"id": "x"}, "req")

    def test_settings_file_permissions_and_roundtrip(self) -> None:
        storage.save_saved_settings(
            {
                "api_key": "sk-secret-123456",
                "base_url": "https://example.com/v1",
                "model": "test-model",
            }
        )
        path = storage.settings_path()
        self.assertTrue(path.is_file())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)

        saved = storage.load_saved_settings()
        self.assertEqual(saved["api_key"], "sk-secret-123456")
        self.assertEqual(saved["model"], "test-model")

        settings = llm_env_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(settings["api_key"], "sk-secret-123456")
        self.assertEqual(settings["base_url"], "https://example.com/v1")

        public = public_llm_settings()
        self.assertTrue(public["api_key_configured"])
        self.assertNotIn("api_key", public)
        self.assertNotIn("sk-secret-123456", json.dumps(public, ensure_ascii=False))

    def test_env_used_when_no_saved_settings(self) -> None:
        with mock.patch.dict(os.environ, {"QWQ_LLM_API_KEY": "env-key"}, clear=False):
            settings = llm_env_settings()
            self.assertIsNotNone(settings)
            self.assertEqual(settings["api_key"], "env-key")
            self.assertEqual(agent_from_env().mode, "llm")
        self.assertEqual(agent_from_env().mode, "offline-demo")


class ServerSettingsWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self._patch = mock.patch.dict(os.environ, {}, clear=False)
        self._patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        os.environ["QWQ_AUTH_DISABLED"] = "1"
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._patch.stop()
        self._tmp.cleanup()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _request(self, path: str, method: str = "GET", payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        request = urllib.request.Request(
            self._url(path), data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            exc.close()
            try:
                return exc.code, json.loads(body)
            except ValueError:
                return exc.code, {"raw": body}

    def test_settings_get_and_save_flow(self) -> None:
        code, data = self._request("/api/settings")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["api_key_configured"])
        self.assertEqual(data["model"], "kimi-k3")
        self.assertEqual(data["storage_dir"], self._tmp.name)

        code, saved = self._request(
            "/api/settings",
            "POST",
            {
                "api_key": "sk-test-1234567890",
                "base_url": "https://api.example.com/v1",
                "model": "test-model",
                "timeout": 60,
                "max_tokens": 4096,
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["api_key_configured"])
        self.assertTrue(saved["api_key_hint"].endswith("7890"))
        self.assertNotIn("sk-test-1234567890", json.dumps(saved, ensure_ascii=False))

        code, health = self._request("/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(health["mode"], "llm")
        self.assertEqual(health["model"], "test-model")
        self.assertTrue(health["llm_configured"])

        # An empty api_key on update keeps the existing key.
        code, updated = self._request(
            "/api/settings",
            "POST",
            {
                "api_key": "",
                "base_url": "https://api.example.com/v1",
                "model": "test-model-2",
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(updated["api_key_configured"])
        self.assertEqual(updated["model"], "test-model-2")

        code, bad = self._request("/api/settings", "POST", {"base_url": "not-a-url"})
        self.assertEqual(code, 400)
        self.assertFalse(bad["ok"])

        provider_ids = {item["id"] for item in data["providers"]}
        self.assertIn("deepseek", provider_ids)
        self.assertIn("moonshot", provider_ids)
        self.assertIn("qwen", provider_ids)
        deepseek = next(item for item in data["providers"] if item["id"] == "deepseek")
        self.assertEqual(deepseek["base_url"], "https://api.deepseek.com/v1")
        self.assertIn(
            {"id": "deepseek-flash", "label": "DeepSeek Flash"},
            deepseek["models"],
        )

    def test_settings_model_validation_and_base_url_normalization(self) -> None:
        code, saved = self._request(
            "/api/settings",
            "POST",
            {
                "base_url": "https://api.example.com/v1/chat/completions/",
                "model": "test-model",
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(saved["base_url"], "https://api.example.com/v1")

        code, bad = self._request(
            "/api/settings", "POST", {"model": "deepseek v4.1flash"}
        )
        self.assertEqual(code, 400)
        self.assertFalse(bad["ok"])
        self.assertIn("model", bad["error"])

    def test_settings_test_connection_endpoint(self) -> None:
        code, _ = self._request(
            "/api/settings",
            "POST",
            {
                "api_key": "sk-test-1234567890",
                "base_url": "https://api.example.com/v1",
                "model": "test-model",
            },
        )
        self.assertEqual(code, 200)
        with mock.patch(
            "src.web.server.probe_api_connection",
            return_value={
                "ok": True,
                "message": "连接成功（发现 2 个模型）",
                "models": ["test-model", "other-model"],
            },
        ) as mocked:
            code, data = self._request("/api/settings/test", "POST", {})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertIn("连接成功", data["message"])
        self.assertEqual(data["models"], ["test-model", "other-model"])
        self.assertEqual(mocked.call_args.kwargs["api_key"], "sk-test-1234567890")
        self.assertEqual(
            mocked.call_args.kwargs["base_url"], "https://api.example.com/v1"
        )
        self.assertEqual(mocked.call_args.kwargs["model"], "test-model")

        with mock.patch(
            "src.web.server.probe_api_connection",
            return_value={
                "ok": False,
                "message": "HTTP 401: invalid key",
                "models": [],
            },
        ):
            code, data = self._request("/api/settings/test", "POST", {})
        self.assertEqual(code, 502)
        self.assertFalse(data["ok"])
        self.assertIn("HTTP 401", data["error"])

    def test_validate_endpoint(self) -> None:
        code, data = self._request(
            "/api/validate", "POST", {"workflow": offline_demo_workflow("测试")}
        )
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["validation"]["is_valid"])

        code, data = self._request(
            "/api/validate", "POST", {"workflow": {"id": "x"}}
        )
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["validation"]["is_valid"])
        self.assertTrue(data["validation"]["errors"])

    def test_workflow_save_list_load_delete(self) -> None:
        workflow = offline_demo_workflow("测试")
        code, saved = self._request(
            "/api/workflows",
            "POST",
            {"workflow": workflow, "requirement": "生成测试工作流", "layout": {"n1": {"x": 10, "y": 20}}},
        )
        self.assertEqual(code, 200)
        self.assertTrue(saved["ok"])
        workflow_id = saved["workflow"]["id"]
        self.assertEqual(saved["workflow"]["node_count"], len(workflow["nodes"]))
        self.assertEqual(saved["storage_dir"], self._tmp.name)

        code, listing = self._request("/api/workflows")
        self.assertEqual(code, 200)
        self.assertEqual(len(listing["workflows"]), 1)
        self.assertEqual(listing["workflows"][0]["id"], workflow_id)

        code, loaded = self._request(f"/api/workflows/{workflow_id}")
        self.assertEqual(code, 200)
        self.assertEqual(loaded["workflow"], workflow)
        self.assertEqual(loaded["requirement"], "生成测试工作流")
        self.assertEqual(loaded["layout"], {"n1": {"x": 10, "y": 20}})

        code, bad = self._request(
            "/api/workflows", "POST", {"workflow": {"id": "broken"}}
        )
        self.assertEqual(code, 400)
        self.assertFalse(bad["ok"])

        code, deleted = self._request(f"/api/workflows/{workflow_id}", "DELETE")
        self.assertEqual(code, 200)
        self.assertTrue(deleted["ok"])

        code, missing = self._request(f"/api/workflows/{workflow_id}")
        self.assertEqual(code, 404)

    def test_new_pages_served(self) -> None:
        checks = {
            "/try": "试用工作流",
            "/workflows": "我的工作流",
            "/settings": "API 设置",
        }
        for path, marker in checks.items():
            with urllib.request.urlopen(self._url(path), timeout=5) as response:
                html = response.read().decode("utf-8")
            self.assertIn(marker, html, msg=path)

        with urllib.request.urlopen(self._url("/"), timeout=5) as response:
            home = response.read().decode("utf-8")
        self.assertIn("setupBanner", home)
        self.assertIn("/settings", home)


if __name__ == "__main__":
    unittest.main(verbosity=2)
