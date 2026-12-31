from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.mcp_client import (  # noqa: E402
    MCP_SERVERS,
    McpError,
    StdioMcpClient,
    list_mcp_tools,
)


class _HtmlHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = (
            "<html><head><title>测试页</title><style>.bad { color: red; }</style></head>"
            "<body><h1>第一章 论语</h1><script>alert('bad_script')</script>"
            "<p>学而时习之，不亦说乎。</p></body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


class StdioMcpClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"}, clear=False)
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()

    def test_handshake_list_tools_and_process_cleanup(self) -> None:
        with StdioMcpClient(MCP_SERVERS["local_tools"]["command"]) as client:
            proc = client._proc
            self.assertEqual(client.server_info.get("name"), "qwq-local-stdio-tools")
            self.assertTrue(client.protocol_version)
            tools = client.list_tools()
            names = {t["name"] for t in tools}
            self.assertEqual(names, {"text_stats", "fetch_web_text"})
            for t in tools:
                self.assertIn("inputSchema", t)
                self.assertIn("description", t)
        self.assertIsNotNone(proc.poll(), "child process must be terminated after context exit")

    def test_list_mcp_tools_helper_uses_hardcoded_servers(self) -> None:
        tools = list_mcp_tools()
        self.assertEqual({t["name"] for t in tools}, {"text_stats", "fetch_web_text"})
        with self.assertRaises(McpError) as ctx:
            list_mcp_tools("not_exists")
        self.assertEqual(ctx.exception.code, "UNKNOWN_SERVER")

    def test_call_text_stats_with_interleaved_notifications(self) -> None:
        with StdioMcpClient(MCP_SERVERS["local_tools"]["command"]) as client:
            sample = "你好 世界\n第二行"
            result = client.call_tool("text_stats", {"text": sample})
            self.assertFalse(result.get("isError", False))
            data = json.loads(client.extract_text(result))
            self.assertEqual(data["chars"], len(sample))
            self.assertEqual(data["lines"], 2)
            self.assertEqual(data["non_space_chars"], sum(1 for ch in sample if not ch.isspace()))

    def test_fetch_web_text_strips_tags_scripts_and_styles(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HtmlHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}/lesson"
        try:
            # Local test server is in the blocked loopback range by default.
            with mock.patch.dict(
                os.environ, {"QWQ_MCP_ALLOW_PRIVATE_FETCH": "1"}, clear=False
            ):
                with StdioMcpClient(MCP_SERVERS["local_tools"]["command"]) as client:
                    result = client.call_tool(
                        "fetch_web_text", {"url": url, "max_chars": 1000}
                    )
            self.assertFalse(result.get("isError", False))
            payload = json.loads(client.extract_text(result))
            self.assertIn("第一章 论语", payload["text"])
            self.assertIn("学而时习之，不亦说乎。", payload["text"])
            self.assertNotIn("alert", payload["text"])
            self.assertNotIn("color: red", payload["text"])
            self.assertNotIn("<", payload["text"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_fetch_web_text_blocks_loopback_by_default(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HtmlHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}/lesson"
        try:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("QWQ_MCP_ALLOW_PRIVATE_FETCH", None)
                with StdioMcpClient(MCP_SERVERS["local_tools"]["command"]) as client:
                    result = client.call_tool(
                        "fetch_web_text", {"url": url, "max_chars": 1000}
                    )
            self.assertTrue(result.get("isError", False))
            self.assertIn("内网", client.extract_text(result))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_protocol_error_raises_and_tool_error_returns_is_error(self) -> None:
        with StdioMcpClient(MCP_SERVERS["local_tools"]["command"]) as client:
            with self.assertRaises(McpError) as ctx:
                client.call_tool("nonexistent_tool", {})
            self.assertEqual(ctx.exception.code, -32602)

            tool_err = client.call_tool("fetch_web_text", {"url": "ftp://invalid-url"})
            self.assertTrue(tool_err.get("isError"))

    def test_request_timeout_raises_mcp_error_and_cleans_up(self) -> None:
        code = (
            "import sys, json, time\n"
            "msg = json.loads(sys.stdin.readline())\n"
            "res = {'protocolVersion': '2024-11-05', 'capabilities': {}, 'serverInfo': {'name': 'sleepy'}}\n"
            "sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        with StdioMcpClient([sys.executable, "-u", "-c", code], timeout=0.8) as client:
            proc = client._proc
            with self.assertRaises(McpError) as ctx:
                client.call_tool("slow_tool", {}, timeout=0.8)
            self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.assertIsNotNone(proc.poll())

    def test_failed_initialize_cleans_up_spawned_process(self) -> None:
        client = StdioMcpClient([sys.executable, "-u", "-c", "import sys; sys.exit(3)"])
        with self.assertRaises(McpError) as ctx:
            client.start()
        self.assertEqual(ctx.exception.code, "PROCESS_EXITED")
        self.assertEqual(client._proc.poll(), 3)

    def test_env_override_passed_to_child(self) -> None:
        code = (
            "import sys, json, os\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line)\n"
            "    if m.get('method') == 'initialize':\n"
            "        r = {'protocolVersion': '2024-11-05', 'capabilities': {}, 'serverInfo': {'name': os.environ.get('QWQ_TEST_TOKEN','')}}\n"
            "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':r}) + '\\n')\n"
            "        sys.stdout.flush()\n"
        )
        with StdioMcpClient([sys.executable, "-u", "-c", code], env={"QWQ_TEST_TOKEN": "injected_env_value"}) as client:
            self.assertEqual(client.server_info.get("name"), "injected_env_value")


if __name__ == "__main__":
    unittest.main()
