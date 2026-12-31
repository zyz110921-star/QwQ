from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core import accounts, mcp_client  # noqa: E402
from src.core.executor import execute_workflow  # noqa: E402
from src.validators.node_config_validator import (  # noqa: E402
    TOOL_WHITELIST,
    validate_runtime_workflow,
)
from src.web.server import QwQHandler  # noqa: E402

MCP_FORBIDDEN_TEXT = "管理员未开放成员使用 MCP 本地工具"


def make_mcp_workflow(arguments: dict, *, mcp_tool: str = "text_stats", server: str = "local_tools") -> dict:
    return {
        "id": "wf_mcp_test",
        "name": "mcp test",
        "version": "0.2.0",
        "input_schema": [{"name": "payload", "type": "object"}],
        "output_schema": [{"name": "summary", "type": "string"}],
        "error_handling": {"strategy": "retry_then_fail", "max_retries": 3},
        "nodes": [
            {
                "id": "mcp_node",
                "type": "tool",
                "name": "调用外部MCP",
                "config": {
                    "tool_name": "mcp",
                    "mcp_server": server,
                    "mcp_tool": mcp_tool,
                    "arguments": arguments,
                },
                "output_schema": [{"name": "result", "type": "object"}],
            },
            {
                "id": "fmt",
                "type": "transform",
                "name": "格式化结果",
                "config": {"template": "字数={result.chars}，非空白={result.non_space_chars}，行数={result.lines}"},
                "output_schema": [{"name": "summary", "type": "string"}],
            },
        ],
        "connections": [{"source": "mcp_node", "target": "fmt"}],
    }


class _WebHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        html = (
            "<html><head><style>body{display:none}</style></head><body>"
            "<h1>外部网页标题</h1><script>window.stealKey()</script><p>干净的正文段落内容</p></body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def log_message(self, *args) -> None:
        pass


class McpStaticValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(
            os.environ,
            {
                "no_proxy": "*",
                "NO_PROXY": "*",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def assert_code(self, wf: dict, code: str, path: str) -> None:
        result = validate_runtime_workflow(wf)
        self.assertFalse(result.is_valid)
        found = [(e.code, e.path) for e in result.errors]
        self.assertIn((code, path), found, msg=f"expected {(code, path)} in {found}")

    def test_whitelist_includes_mcp(self) -> None:
        self.assertIn("mcp", TOOL_WHITELIST)

    def test_config_rules(self) -> None:
        self.assert_code(
            make_mcp_workflow({}, server=""),
            "INVALID_MCP_SERVER",
            "/nodes/0/config/mcp_server",
        )
        self.assert_code(
            make_mcp_workflow({}, server="not_configured"),
            "INVALID_MCP_SERVER",
            "/nodes/0/config/mcp_server",
        )
        wf_tool_blank = make_mcp_workflow({})
        wf_tool_blank["nodes"][0]["config"]["mcp_tool"] = "   "
        self.assert_code(wf_tool_blank, "MISSING_MCP_TOOL", "/nodes/0/config/mcp_tool")

        for bad_args in ("not-dict", [1, 2], 123):
            self.assert_code(
                make_mcp_workflow(bad_args),
                "INVALID_MCP_ARGUMENTS",
                "/nodes/0/config/arguments",
            )

        wf_wrong_tool_name = make_mcp_workflow({})
        wf_wrong_tool_name["nodes"][0]["config"]["tool_name"] = "text_stats"
        self.assert_code(wf_wrong_tool_name, "UNKNOWN_TOOL_NAME", "/nodes/0/config/tool_name")

    def test_valid_mcp_config_and_no_subprocess_during_static_check(self) -> None:
        wf = make_mcp_workflow({"text": "{payload.poem}"})
        wf["input_schema"] = [{"name": "payload", "type": "object"}]
        with mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn")), \
             mock.patch("src.core.mcp_client.list_mcp_tools", side_effect=AssertionError("must not list")):
            result = validate_runtime_workflow(wf)
            self.assertTrue(result.is_valid, msg=str(result.errors))

    def test_unknown_variable_in_arguments_static_precheck(self) -> None:
        self.assert_code(
            make_mcp_workflow({"text": "{ghost_text}"}),
            "UNKNOWN_TEMPLATE_VARIABLE",
            "/nodes/0/config/arguments",
        )


class McpExecutorIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(
            os.environ,
            {
                "no_proxy": "*",
                "NO_PROXY": "*",
                # fetch_web_text tests use a loopback fixture server.
                "QWQ_MCP_ALLOW_PRIVATE_FETCH": "1",
            },
            clear=False,
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def test_real_text_stats_with_dot_path_and_downstream_result_chained(self) -> None:
        poem = "床前明月光\n疑是地上霜"
        wf = make_mcp_workflow({"text": "{payload.poem}"})
        ctx = execute_workflow(wf, {"payload": {"poem": poem}}, allow_mcp=True)
        self.assertEqual(ctx["status"], "succeeded", msg=str(ctx))
        self.assertEqual(ctx["outputs"]["summary"], "字数=11，非空白=10，行数=2")

    def test_real_fetch_web_text_strips_script_and_style(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _WebHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}/page"
        try:
            wf = {
                "id": "wf_fetch_mcp",
                "name": "fetch mcp",
                "version": "0.2.0",
                "input_schema": [{"name": "target_url", "type": "string"}],
                "output_schema": [{"name": "content", "type": "string"}],
                "nodes": [
                    {
                        "id": "fetch",
                        "type": "tool",
                        "name": "抓网页正文",
                        "config": {
                            "tool_name": "mcp",
                            "mcp_server": "local_tools",
                            "mcp_tool": "fetch_web_text",
                            "arguments": {"url": "{target_url}", "max_chars": 2000},
                        },
                        "output_schema": [{"name": "text", "type": "string"}],
                    },
                    {
                        "id": "pick",
                        "type": "transform",
                        "name": "取正文",
                        "config": {"template": "{text}"},
                        "output_schema": [{"name": "content", "type": "string"}],
                    },
                ],
                "connections": [{"source": "fetch", "target": "pick"}],
            }
            ctx = execute_workflow(wf, {"target_url": url}, allow_mcp=True)
            self.assertEqual(ctx["status"], "succeeded", msg=str(ctx))
            body = ctx["outputs"]["content"]
            self.assertIn("外部网页标题", body)
            self.assertIn("干净的正文段落内容", body)
            self.assertNotIn("stealKey", body)
            self.assertNotIn("display:none", body)
            self.assertNotIn("<p>", body)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_empty_template_raises_without_retry_and_no_mcp_call(self) -> None:
        wf = make_mcp_workflow({"text": "{payload.poem}"})
        with mock.patch("src.core.mcp_client.call_mcp_tool") as call_mock:
            ctx = execute_workflow(wf, {"payload": {"poem": "   "}}, allow_mcp=True)
        self.assertEqual(ctx["status"], "failed")
        node = ctx["node_results"]["mcp_node"]
        self.assertEqual(node["error"]["code"], "TEMPLATE_VALUE_EMPTY")
        self.assertEqual(len(node["attempts"]), 1)
        call_mock.assert_not_called()

    def test_is_error_and_transport_timeout_retry_semantics(self) -> None:
        wf = make_mcp_workflow({"text": "{payload.poem}"})
        with mock.patch(
            "src.core.mcp_client.call_mcp_tool",
            return_value={"isError": True, "content": [{"type": "text", "text": "外部工具参数错误"}]},
        ):
            ctx = execute_workflow(wf, {"payload": {"poem": "abc"}}, allow_mcp=True)
        node = ctx["node_results"]["mcp_node"]
        self.assertEqual(node["error"]["code"], "MCP_TOOL_ERROR")
        self.assertEqual(len(node["attempts"]), 1)

        wf2 = make_mcp_workflow({"text": "{payload.poem}"})
        wf2["error_handling"] = {"strategy": "retry_then_fail", "max_retries": 2}
        with mock.patch(
            "src.core.mcp_client.call_mcp_tool",
            side_effect=mcp_client.McpError("超时", code="TIMEOUT"),
        ):
            ctx2 = execute_workflow(wf2, {"payload": {"poem": "abc"}}, allow_mcp=True)
        node2 = ctx2["node_results"]["mcp_node"]
        self.assertEqual(node2["error"]["code"], "MCP_TIMEOUT")
        self.assertEqual(len(node2["attempts"]), 3, "TIMEOUT transport errors should be retryable")

    def test_executor_allow_mcp_false_blocks_with_chinese_message(self) -> None:
        wf = make_mcp_workflow({"text": "{payload.poem}"})
        with mock.patch("src.core.mcp_client.call_mcp_tool") as call_mock:
            ctx = execute_workflow(wf, {"payload": {"poem": "abc"}}, allow_mcp=False)
        node = ctx["node_results"]["mcp_node"]
        self.assertEqual(node["error"]["code"], "MCP_FORBIDDEN")
        self.assertIn(MCP_FORBIDDEN_TEXT, node["error"]["message"])
        call_mock.assert_not_called()


class _BaseHttpTest(unittest.TestCase):
    def start_server(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def req(self, method: str, path: str, payload: dict | None = None, cookie: str = "") -> tuple[int, dict, dict]:
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with self.opener.open(r, timeout=25) as resp:
                raw = resp.read().decode("utf-8")
                hdrs = {k: v for k, v in resp.headers.items()}
                return resp.status, json.loads(raw) if raw else {}, hdrs
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            hdrs = {k: v for k, v in exc.headers.items()}
            exc.close()
            return exc.code, json.loads(raw) if raw else {}, hdrs


class McpLocalHttpTest(_BaseHttpTest, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ,
            {
                "QWQ_DATA_DIR": self._tmp.name,
                "QWQ_AUTH_DISABLED": "1",
                "no_proxy": "*",
                "NO_PROXY": "*",
            },
            clear=False,
        )
        self._env.start()
        self.start_server()

    def tearDown(self) -> None:
        self.stop_server()
        self._env.stop()
        self._tmp.cleanup()

    def test_mcp_endpoints_and_local_run(self) -> None:
        st, servers, _ = self.req("GET", "/api/mcp/servers")
        self.assertEqual(st, 200)
        self.assertTrue(servers["mcp_enabled"])
        self.assertIn("local_tools", [s["name"] for s in servers["servers"]])
        local = next(s for s in servers["servers"] if s["name"] == "local_tools")
        self.assertTrue(local["available"])
        self.assertTrue(local["description"])

        st, tools, _ = self.req("GET", "/api/mcp/tools?server=local_tools")
        self.assertEqual(st, 200)
        self.assertTrue(tools["ok"])
        self.assertIn("text_stats", [t["name"] for t in tools["tools"]])
        st_schema = next(t for t in tools["tools"] if t["name"] == "text_stats")["inputSchema"]
        self.assertIn("text", st_schema.get("properties", {}))

        st, bad, _ = self.req("GET", "/api/mcp/tools?server=unknown_one")
        self.assertEqual(st, 400)
        self.assertFalse(bad["ok"])

        with mock.patch.dict(
            mcp_client.MCP_SERVERS,
            {"broken_srv": {"command": ["/nonexistent-dir/nonexistent-bin"], "description": "坏的"}},
        ):
            st, err, _ = self.req("GET", "/api/mcp/tools?server=broken_srv")
            self.assertEqual(st, 502)
            self.assertFalse(err["ok"])
            self.assertIn("MCP", err["error"])
            self.assertNotIn("Traceback", json.dumps(err))

        wf = make_mcp_workflow({"text": "{payload.poem}"})
        with mock.patch("subprocess.Popen", side_effect=AssertionError("validate must not spawn")):
            st, val, _ = self.req("POST", "/api/validate", {"workflow": wf})
            self.assertEqual(st, 200)
            self.assertTrue(val["validation"]["is_valid"])

        st, run, _ = self.req("POST", "/api/run", {"workflow": wf, "inputs": {"payload": {"poem": "春眠不觉晓\n处处闻啼鸟"}}})
        self.assertEqual(st, 200)
        self.assertTrue(run["ok"])
        self.assertEqual(run["context"]["outputs"]["summary"], "字数=11，非空白=10，行数=2")


class McpMultiUserPermissionTest(_BaseHttpTest, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ,
            {
                "QWQ_DATA_DIR": self._tmp.name,
                "APP_MASTER_KEY": "0123456789abcdef" * 4,
                "no_proxy": "*",
                "NO_PROXY": "*",
            },
            clear=False,
        )
        self._env.start()
        os.environ.pop("QWQ_AUTH_DISABLED", None)
        os.environ.pop("QWQ_MCP_ALLOW_MEMBERS", None)
        accounts.init_db()
        self.owner = accounts.setup_owner("owner_user", "OwnerPass123!")
        invite = accounts.create_invite(self.owner["id"])
        self.member = accounts.register_with_invite(invite["code"], "member_user", "MemberPass123!")
        self.start_server()
        self.owner_cookie = self._login("owner_user", "OwnerPass123!")
        self.member_cookie = self._login("member_user", "MemberPass123!")

    def tearDown(self) -> None:
        self.stop_server()
        self._env.stop()
        self._tmp.cleanup()

    def _login(self, username: str, password: str) -> str:
        st, data, hdrs = self.req("POST", "/api/auth/login", {"username": username, "password": password})
        self.assertEqual(st, 200, msg=str(data))
        raw_cookie = hdrs.get("Set-Cookie") or ""
        self.assertIn("qwq_session=", raw_cookie)
        return raw_cookie.split(";", 1)[0]

    def test_member_disabled_by_default_and_can_be_enabled_by_env(self) -> None:
        st, servers, _ = self.req("GET", "/api/mcp/servers", cookie=self.member_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(servers["mcp_enabled"])

        st, tools, _ = self.req("GET", "/api/mcp/tools?server=local_tools", cookie=self.member_cookie)
        self.assertEqual(st, 403)
        self.assertEqual(tools["error"], MCP_FORBIDDEN_TEXT)

        wf = make_mcp_workflow({"text": "{payload.poem}"})
        st, val, _ = self.req("POST", "/api/validate", {"workflow": wf}, cookie=self.member_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(val["validation"]["is_valid"], msg=str(val))

        with mock.patch("src.web.server.execute_workflow") as exec_mock:
            st, run, _ = self.req(
                "POST",
                "/api/run",
                {"workflow": wf, "inputs": {"payload": {"poem": "红豆生南国"}}},
                cookie=self.member_cookie,
            )
        self.assertEqual(st, 403)
        self.assertEqual(run["error"], MCP_FORBIDDEN_TEXT)
        exec_mock.assert_not_called()

        with mock.patch.dict(os.environ, {"QWQ_MCP_ALLOW_MEMBERS": "1"}):
            st, servers2, _ = self.req("GET", "/api/mcp/servers", cookie=self.member_cookie)
            self.assertTrue(servers2["mcp_enabled"])
            st, run2, _ = self.req(
                "POST",
                "/api/run",
                {"workflow": wf, "inputs": {"payload": {"poem": "红豆生南国"}}},
                cookie=self.member_cookie,
            )
            self.assertEqual(st, 200, msg=str(run2))
            self.assertTrue(run2["ok"])

    def test_owner_allowed_without_env_flag(self) -> None:
        st, servers, _ = self.req("GET", "/api/mcp/servers", cookie=self.owner_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(servers["mcp_enabled"])

        wf = make_mcp_workflow({"text": "{payload.poem}"})
        st, run, _ = self.req(
            "POST",
            "/api/run",
            {"workflow": wf, "inputs": {"payload": {"poem": "粒粒皆辛苦"}}},
            cookie=self.owner_cookie,
        )
        self.assertEqual(st, 200, msg=str(run))
        self.assertTrue(run["ok"])
        self.assertEqual(run["context"]["outputs"]["summary"], "字数=5，非空白=5，行数=1")


if __name__ == "__main__":
    unittest.main()
