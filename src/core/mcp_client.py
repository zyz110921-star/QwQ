"""Lightweight stdlib-only MCP client (stdio transport, Phase 1).

Supports MCP protocol ``initialize`` handshake (required by the stdio spec),
``tools/list`` and ``tools/call``.  Server commands are configured in
``MCP_SERVERS`` (hardcoded for Phase 1).  Tool execution errors reported by the
server come back as ``result["isError"] is True``; protocol/transport errors
raise :class:`McpError`.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

MCP_PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "qwq-stdio-mcp-client", "version": "0.1.0"}
DEFAULT_TIMEOUT = 20.0
INIT_TIMEOUT = 20.0
MCP_MEMBER_FORBIDDEN_MESSAGE = "管理员未开放成员使用 MCP 本地工具"

_DEMO_SERVER_SCRIPT = Path(__file__).resolve().with_name("mcp_demo_server.py")

MCP_SERVERS: dict[str, dict[str, Any]] = {
    "local_tools": {
        "command": [sys.executable, "-u", str(_DEMO_SERVER_SCRIPT)],
        "description": "本地演示工具服务：文本统计、网页正文抓取去标签（纯标准库）",
    },
    "official_everything": {
        "command": ["npx", "-y", "@modelcontextprotocol/server-everything"],
        "description": "MCP 官方示例测试服务（通过 npx 启动）",
    },
}


class McpError(RuntimeError):
    def __init__(self, message: str, *, code: Any = "MCP_ERROR") -> None:
        super().__init__(message)
        self.code = code


class StdioMcpClient:
    def __init__(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        init_timeout: float = INIT_TIMEOUT,
        env: dict[str, str] | None = None,
    ) -> None:
        if not isinstance(command, list) or not command:
            raise ValueError("MCP server command must be a non-empty list")
        self.command = [str(part) for part in command]
        self.cwd = cwd
        self.timeout = float(timeout)
        self.init_timeout = float(init_timeout)
        self._env_extra = dict(env or {})
        self._proc: subprocess.Popen[bytes] | None = None
        self._inbox: queue.Queue[Any] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._threads: list[threading.Thread] = []
        self._rpc_lock = threading.Lock()
        self._next_id = 0
        self._started = False
        self._closed = False
        self.server_info: dict[str, Any] = {}
        self.protocol_version: str | None = None

    def start(self) -> "StdioMcpClient":
        if self._started:
            return self
        if self._closed:
            raise McpError("MCP client 已关闭，不能重复启动", code="CLIENT_CLOSED")
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                env={**os.environ, **self._env_extra},
                bufsize=0,
            )
        except OSError as exc:
            raise McpError(f"无法启动 MCP 进程 {self.command[0]!r}：{exc}", code="SPAWN_FAILED") from exc

        for target, name in (
            (self._read_stdout, "mcp-stdout-reader"),
            (self._read_stderr, "mcp-stderr-reader"),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        self._started = True

        try:
            result = self._request(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": CLIENT_INFO,
                },
                timeout=self.init_timeout,
            )
            self.protocol_version = result.get("protocolVersion")
            self.server_info = result.get("serverInfo") or {}
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise
        return self

    def __enter__(self) -> "StdioMcpClient":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def list_tools(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            params: dict[str, Any] = {}
            if cursor:
                params["cursor"] = cursor
            result = self._request("tools/list", params, timeout=timeout or self.timeout)
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        result = self._request(
            "tools/call",
            {"name": str(name), "arguments": arguments or {}},
            timeout=timeout or self.timeout,
        )
        return result

    @staticmethod
    def extract_text(result: dict[str, Any]) -> str:
        return extract_text(result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        for t in self._threads:
            t.join(timeout=1.5)
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass

    def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise McpError("MCP server 进程未运行", code="PROCESS_EXITED")
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpError(f"写入 MCP 进程 stdin 失败：{exc}", code="BROKEN_PIPE") from exc

    def _request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout: float,
    ) -> dict[str, Any]:
        if not self._started or self._closed:
            raise McpError("MCP client 尚未启动或已关闭", code="CLIENT_NOT_STARTED")
        with self._rpc_lock:
            self._next_id += 1
            req_id = self._next_id
            self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise McpError(
                        f"MCP 请求超时：{method}（{timeout} 秒内未收到响应）",
                        code="TIMEOUT",
                    )
                try:
                    msg = self._inbox.get(timeout=remaining)
                except queue.Empty:
                    raise McpError(
                        f"MCP 请求超时：{method}（{timeout} 秒内未收到响应）",
                        code="TIMEOUT",
                    ) from None
                if msg is None:
                    rc = self._proc.poll() if self._proc is not None else None
                    raise McpError(
                        f"MCP server 进程已退出（退出码 {rc}）。{self._stderr_tail()}",
                        code="PROCESS_EXITED",
                    )
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" in msg:
                    self._write({
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32601, "message": "Method not supported by QwQ Phase 1 client"},
                    })
                    continue
                if msg.get("id") != req_id:
                    continue
                if "error" in msg:
                    err = msg.get("error") or {}
                    raise McpError(
                        f"MCP 协议错误（{err.get('code')}）：{err.get('message')}",
                        code=err.get("code", "RPC_ERROR"),
                    )
                result = msg.get("result")
                return result if isinstance(result, dict) else {"value": result}

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._inbox.put(None)
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                self._inbox.put(msg)
        finally:
            self._inbox.put(None)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for raw_line in proc.stderr:
            text = raw_line.decode("utf-8", "replace").strip()
            if text:
                self._stderr_lines.append(text)
                if len(self._stderr_lines) > 40:
                    del self._stderr_lines[: len(self._stderr_lines) - 40]

    def _stderr_tail(self) -> str:
        if not self._stderr_lines:
            return ""
        return " stderr 末尾：" + " | ".join(self._stderr_lines[-3:])[:400]


def extract_text(result: dict[str, Any]) -> str:
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list):
        return ""
    pieces = [
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(p for p in pieces if p)


def mcp_access_allowed(user: dict[str, Any] | None = None) -> bool:
    if os.environ.get("QWQ_MCP_ALLOW_MEMBERS", "") == "1":
        return True
    if os.environ.get("QWQ_AUTH_DISABLED", "") == "1":
        return True
    return bool(user and user.get("role") == "owner")


def mcp_server_public_info() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name, cfg in MCP_SERVERS.items():
        command = cfg.get("command") or []
        executable = str(command[0]) if command else ""
        items.append(
            {
                "name": name,
                "description": str(cfg.get("description") or ""),
                "command_available": bool(executable and shutil.which(executable)),
            }
        )
    return items


def _server_config(server_name: str) -> dict[str, Any]:
    if server_name not in MCP_SERVERS:
        raise McpError(f"未知 MCP 服务名 {server_name!r}，可选：{list(MCP_SERVERS)}", code="UNKNOWN_SERVER")
    return MCP_SERVERS[server_name]


def list_mcp_tools(server_name: str = "local_tools") -> list[dict[str, Any]]:
    cfg = _server_config(server_name)
    with StdioMcpClient(cfg["command"]) as client:
        return client.list_tools()


def call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    server_name: str = "local_tools",
) -> dict[str, Any]:
    cfg = _server_config(server_name)
    with StdioMcpClient(cfg["command"]) as client:
        return client.call_tool(tool_name, arguments)


def demo() -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class _DemoPageHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            html = (
                "<html><head><title>语文示例页</title><style>body{color:red}</style></head><body>"
                "<h1>唐诗赏析：蜀道难</h1><script>alert('script_should_not_appear')</script>"
                "<p>李白名句：蜀道之难，难于上青天。</p><p>这是一段网页正文，标签已被外部工具剥掉。</p>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _DemoPageHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    page_url = f"http://127.0.0.1:{httpd.server_address[1]}/tangshi"

    try:
        print("=== QwQ 轻量 MCP Client（stdio）第一阶段演示 ===")
        print(f"硬编码服务：local_tools -> {MCP_SERVERS['local_tools']['command']}")
        print("1) 启动外部 MCP 进程并完成 initialize 握手 ...")
        with StdioMcpClient(MCP_SERVERS["local_tools"]["command"]) as client:
            print(f"   握手成功：serverInfo={client.server_info}，协商协议版本={client.protocol_version}")
            print("2) 调用 tools/list 获取外部工具清单：")
            tools = client.list_tools()
            for i, tool in enumerate(tools, 1):
                required = (tool.get("inputSchema") or {}).get("required", [])
                print(f"   [{i}] {tool.get('name')} —— {tool.get('description')}（必填参数：{required}）")

            print("\n3) 调用 tools/call -> text_stats（统计一段中文）")
            sample = "蜀道之难，难于上青天！\n使人听此凋朱颜。"
            r1 = client.call_tool("text_stats", {"text": sample})
            print(f"   输入文本：{sample!r}")
            print(f"   isError={r1.get('isError', False)}，返回内容：{client.extract_text(r1)}")

            print("\n4) 调用 tools/call -> fetch_web_text（抓取网页并剥掉 HTML 标签/脚本）")
            r2 = client.call_tool("fetch_web_text", {"url": page_url, "max_chars": 500})
            print(f"   网页地址：{page_url}")
            print(f"   isError={r2.get('isError', False)}，返回内容：{client.extract_text(r2)}")
        print("\n演示结束，MCP 子进程已自动清理退出。")
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    demo()
