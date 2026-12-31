from __future__ import annotations

import json
import os
import re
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

from src.core.html_export import build_export_html, export_filename  # noqa: E402
from src.web.server import QwQHandler  # noqa: E402


def make_workflow() -> dict:
    return {
        "id": "wf_export_test",
        "name": "本地问候/演示:工作流",
        "version": "0.2.0",
        "description": "验证独立 HTML 导出",
        "input_schema": [{"name": "name", "type": "string", "required": True}],
        "output_schema": [{"name": "result", "type": "string"}],
        "nodes": [
            {
                "id": "format",
                "type": "transform",
                "name": "生成问候",
                "config": {"template": "你好，{name}！"},
                "output_schema": [{"name": "result", "type": "string"}],
            }
        ],
        "connections": [],
        "error_handling": {"strategy": "fail_fast", "max_retries": 0},
    }


class HtmlExportTest(unittest.TestCase):
    def test_embedded_ir_round_trip_and_self_contained(self) -> None:
        workflow = make_workflow()
        page = build_export_html(workflow)
        match = re.search(
            r'<script id="workflow-data" type="application/json">(.*?)</script>',
            page,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        embedded = match.group(1).replace("<\\/", "</")
        self.assertEqual(json.loads(embedded), workflow)
        self.assertNotIn("<script src=", page)
        self.assertNotIn("<link ", page)
        self.assertNotIn("eval(", page)
        self.assertIn("default-src 'none'", page)
        self.assertIn("连接本机 QwQ 服务", page)
        self.assertIn("MCP 本地子进程", page)

    def test_script_closing_and_title_are_escaped(self) -> None:
        workflow = make_workflow()
        workflow["name"] = '<img src=x onerror="alert(1)">'
        workflow["nodes"][0]["config"]["template"] = "安全测试：</script><script>alert(1)</script>"
        page = build_export_html(workflow)
        self.assertIn("&lt;img src=x", page)
        self.assertNotIn("安全测试：</script>", page)
        self.assertIn("安全测试：<\\/script>", page)
        self.assertNotIn("/Users/", page)

    def test_server_api_key_is_not_embedded(self) -> None:
        with mock.patch.dict(os.environ, {"QWQ_LLM_API_KEY": "sk-test-server-secret"}):
            page = build_export_html(make_workflow())
        self.assertNotIn("sk-test-server-secret", page)
        self.assertIn('autocomplete="off"', page)

    def test_filename_is_sanitized(self) -> None:
        self.assertEqual(export_filename(make_workflow()), "本地问候_演示_工作流.html")
        self.assertEqual(export_filename({"name": "  ...  "}), "QwQ工作流.html")


class HtmlExportHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="qwq-export-test-")
        self.env = mock.patch.dict(
            os.environ,
            {
                "QWQ_AUTH_DISABLED": "1",
                "QWQ_DATA_DIR": self.tempdir.name,
                "no_proxy": "*",
                "NO_PROXY": "*",
            },
            clear=False,
        )
        self.env.start()
        self.env_patch = mock.patch.dict(os.environ, {"QWQ_EXPORT_LOCAL_CORS": "0"}, clear=False)
        self.env_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.env_patch.stop()
        self.env.stop()
        self.tempdir.cleanup()

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        origin: str | None = None,
    ) -> tuple[int, dict, dict]:
        headers = {"Content-Type": "application/json"}
        if origin is not None:
            headers["Origin"] = origin
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else {}, dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw else {}, dict(exc.headers)

    def test_export_endpoint_returns_html(self) -> None:
        status, data, _ = self.request("POST", "/api/export/html", {"workflow": make_workflow()})
        self.assertEqual(status, 200, msg=str(data))
        self.assertTrue(data["ok"])
        self.assertEqual(data["filename"], "本地问候_演示_工作流.html")
        self.assertIn("<!doctype html>", data["html"])
        self.assertNotIn("/Users/", data["html"])

    def test_invalid_workflow_cannot_be_exported(self) -> None:
        workflow = make_workflow()
        workflow["nodes"].append(
            {
                "id": "orphan",
                "type": "transform",
                "name": "孤立节点",
                "config": {"template": "bad"},
            }
        )
        status, data, _ = self.request("POST", "/api/export/html", {"workflow": workflow})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertFalse(data["validation"]["is_valid"])
        self.assertTrue(data["validation"]["errors"])

    def test_local_cors_is_closed_by_default(self) -> None:
        status, data, headers = self.request("OPTIONS", "/api/run/stream", origin="null")
        self.assertEqual(status, 403)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertFalse(data["ok"])
        status, _, headers = self.request(
            "OPTIONS", "/api/run/stream", origin="http://localhost:8896"
        )
        self.assertEqual(status, 403)

    def test_file_origin_can_preflight_and_run_on_local_no_auth_server(self) -> None:
        with mock.patch.dict(os.environ, {"QWQ_EXPORT_LOCAL_CORS": "1"}, clear=False):
            status, _, headers = self.request("OPTIONS", "/api/run/stream", origin="null")
            self.assertEqual(status, 204)
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "null")
            self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))
            self.assertIn("Content-Type", headers.get("Access-Control-Allow-Headers", ""))

            status, data, headers = self.request(
                "POST",
                "/api/run",
                {"workflow": make_workflow(), "inputs": {"name": "本地文件"}},
                origin="null",
            )
            self.assertEqual(status, 200, msg=str(data))
            self.assertEqual(data["context"]["status"], "succeeded")
            self.assertEqual(data["context"]["outputs"]["result"], "你好，本地文件！")
            self.assertEqual(headers.get("Access-Control-Allow-Origin"), "null")

    def test_loopback_origin_allowed_but_external_origin_rejected(self) -> None:
        with mock.patch.dict(os.environ, {"QWQ_EXPORT_LOCAL_CORS": "1"}, clear=False):
            status, _, headers = self.request(
                "OPTIONS", "/api/run/stream", origin="http://localhost:8896"
            )
            self.assertEqual(status, 204)
            self.assertEqual(
                headers.get("Access-Control-Allow-Origin"), "http://localhost:8896"
            )

        status, data, headers = self.request(
            "OPTIONS", "/api/run/stream", origin="https://evil.example"
        )
        self.assertEqual(status, 403)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertFalse(data["ok"])

        status, _, _ = self.request(
            "POST", "/api/run", {"workflow": make_workflow()}, origin="https://evil.example"
        )
        self.assertEqual(status, 403)

    def test_cors_does_not_cover_other_api_routes(self) -> None:
        status, _, headers = self.request("OPTIONS", "/api/export/html", origin="null")
        self.assertEqual(status, 403)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        status, _, _ = self.request(
            "POST", "/api/validate", {"workflow": make_workflow()}, origin="null"
        )
        self.assertEqual(status, 403)

    def test_auth_enabled_requires_explicit_cors_switch(self) -> None:
        with mock.patch.dict(os.environ, {"QWQ_AUTH_DISABLED": "0"}, clear=False):
            status, _, headers = self.request("OPTIONS", "/api/run/stream", origin="null")
            self.assertEqual(status, 403)
            self.assertNotIn("Access-Control-Allow-Origin", headers)
            with mock.patch.dict(os.environ, {"QWQ_EXPORT_LOCAL_CORS": "1"}, clear=False):
                status, _, headers = self.request("OPTIONS", "/api/run/stream", origin="null")
                self.assertEqual(status, 204)
                self.assertEqual(headers.get("Access-Control-Allow-Origin"), "null")


if __name__ == "__main__":
    unittest.main()
