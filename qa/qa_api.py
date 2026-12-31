#!/usr/bin/env python3
"""Live API QA suite for QwQ, run against an isolated server.

This is intentionally independent of the unit-test suite: it launches the real
HTTP server as a subprocess with a temporary QWQ_DATA_DIR and a local fake
OpenAI-compatible provider, then exercises the public and admin APIs,
cross-user isolation, quotas, concurrency, persistence and basic abuse cases.

Usage:
    python3 qa/qa_api.py
    QWQ_QA_RUN_DIR=/path/to/artifacts python3 qa/qa_api.py

It writes ``api_results.json`` and ``server.log`` to the run directory. It
never touches ~/.qwq.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.workflow_ir_agent import offline_demo_workflow  # noqa: E402

MOCK_KEY = "sk-mock-key"
MOCK_MODEL = "deepseek-flash"
OWNER = "qa_owner"
OWNER_PASSWORD = "QaPassword123!"
DEFAULT_PASSWORD = "QaPassword123!"


# ---------------------------------------------------------------------------
# Fake OpenAI-compatible provider
# ---------------------------------------------------------------------------

MOCK_STATS = {"models": 0, "chat": 0, "generation": 0, "node": 0, "requests": []}


class MockLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _authorized(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {MOCK_KEY}"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _content_for(self, body: dict) -> str:
        messages = body.get("messages") or []
        system = ""
        user = ""
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("role") == "system" and not system:
                system = str(message.get("content", ""))
            if message.get("role") == "user":
                user = str(message.get("content", ""))
        is_generation = (
            "Workflow IR" in system
            or "请只输出一个 Workflow IR JSON 对象" in user
            or "用户需求：" in user and "workflow" in system.lower()
        )
        if is_generation:
            MOCK_STATS["generation"] += 1
            if "FORCE_INVALID_WORKFLOW" in user:
                return json.dumps({"id": "wf_invalid", "name": "invalid"})
            workflow = offline_demo_workflow("QA mock provider")
            return json.dumps(workflow, ensure_ascii=False)
        MOCK_STATS["node"] += 1
        # Node calls declare their required output_schema fields in the prompt.
        if "字段为：" in user:
            spec = user.split("字段为：", 1)[1].split("。", 1)[0]
            names = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", spec)
            if names:
                return json.dumps(
                    {name: "mock node output" for name in names}, ensure_ascii=False
                )
        return json.dumps({"text": "mock node output"}, ensure_ascii=False)

    def _write_completion(self, content: str, stream: bool) -> None:
        usage = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            step = max(1, len(content) // 11)
            for index in range(0, len(content), step):
                piece = content[index:index + step]
                event = {
                    "id": "chatcmpl-qa",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                    ],
                }
                self.wfile.write(
                    ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode(
                        "utf-8"
                    )
                )
                self.wfile.flush()
            final = {
                "id": "chatcmpl-qa",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            self.wfile.write(
                ("data: " + json.dumps(final, ensure_ascii=False) + "\n\n").encode("utf-8")
            )
            self.wfile.write(
                ("data: " + json.dumps({"choices": [], "usage": usage}, ensure_ascii=False) + "\n\n").encode("utf-8")
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        payload = {
            "id": "chatcmpl-qa",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }
        self._send_json(200, payload)

    def do_GET(self):  # noqa: N802
        if urlparse(self.path).path.rstrip("/") == "/v1/models":
            if not self._authorized():
                self._send_json(401, {"error": {"message": "Invalid API key"}})
                return
            MOCK_STATS["models"] += 1
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": MOCK_MODEL, "object": "model"},
                        {"id": "deepseek-v4-pro", "object": "model"},
                    ],
                },
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": {"message": "bad json"}})
            return
        if path.rstrip("/") == "/v1/chat/completions":
            if not self._authorized():
                self._send_json(401, {"error": {"message": "Invalid API key"}})
                return
            MOCK_STATS["chat"] += 1
            content = self._content_for(body)
            self._write_completion(content, bool(body.get("stream")))
            return
        self._send_json(404, {"error": {"message": "not found"}})


def start_mock_llm():
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockLLMHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


# ---------------------------------------------------------------------------
# HTTP client / test runner
# ---------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def extract_session_cookie(headers) -> str:
    if not headers:
        return ""
    raw = headers.get("Set-Cookie", "") or ""
    match = re.search(r"qwq_session=([^;]+)", raw)
    return match.group(1) if match else ""


class Client:
    def __init__(self, base: str, token: str | None = None, headers: dict | None = None):
        self.base = base.rstrip("/")
        self.token = token
        self.headers = dict(headers or {})
        # Do not pick up proxy env vars; this is localhost-only traffic.
        self.opener = urllib.request.build_opener(
            NoRedirect(), urllib.request.ProxyHandler({})
        )

    def _request(self, method: str, path: str, payload=None, raw=None, headers=None, timeout=30):
        body = None
        request_headers = dict(self.headers)
        if raw is not None:
            body = raw if isinstance(raw, bytes) else raw.encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        elif payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        if headers:
            request_headers.update(headers)
        if self.token:
            request_headers["Cookie"] = f"qwq_session={self.token}"
        request = urllib.request.Request(
            self.base + path,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            response = self.opener.open(request, timeout=timeout)
            status = response.status
            response_headers = response.headers
            content = response.read()
            response.close()
        except urllib.error.HTTPError as exc:
            status = exc.code
            response_headers = exc.headers
            content = exc.read()
            exc.close()
        return status, response_headers, content

    def request(self, method: str, path: str, payload=None, raw=None, headers=None, timeout=30):
        status, response_headers, content = self._request(
            method, path, payload=payload, raw=raw, headers=headers, timeout=timeout
        )
        return status, response_headers, content

    def json(self, method: str, path: str, payload=None, headers=None, timeout=30, raw=None):
        status, response_headers, content = self._request(
            method, path, payload=payload, raw=raw, headers=headers, timeout=timeout
        )
        try:
            data = json.loads(content.decode("utf-8"))
        except Exception:
            data = {"_raw": content.decode("utf-8", "replace")[:1000]}
        return status, data, response_headers

    def login(self, username: str, password: str, headers=None):
        status, data, response_headers = self.json(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
            headers=headers,
        )
        if status == 200 and self.token is None:
            token = extract_session_cookie(response_headers)
            if token:
                self.token = token
        return status, data, response_headers

    def sse(self, path: str, payload: dict, timeout=60):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self.token:
            headers["Cookie"] = f"qwq_session={self.token}"
        request = urllib.request.Request(
            self.base + path, data=body, headers=headers, method="POST"
        )
        try:
            response = self.opener.open(request, timeout=timeout)
            content_type = response.headers.get("Content-Type", "")
            status = response.status
            raw = response.read()
            response.close()
        except urllib.error.HTTPError as exc:
            status = exc.code
            content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
            raw = exc.read()
            exc.close()
        return status, content_type, raw


def parse_sse(raw: bytes):
    frames = []
    for block in raw.decode("utf-8", "replace").split("\n\n"):
        block = block.strip("\n")
        if not block:
            continue
        event = ""
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if event and data_lines:
            try:
                frames.append((event, json.loads("\n".join(data_lines))))
            except Exception:
                pass
    return frames


def raw_http(port: int, method: str, path: str, token: str | None = None, payload=None, timeout=30):
    body = None
    headers = {"Connection": "close"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Cookie"] = f"qwq_session={token}"
    conn = __import__("http.client", fromlist=["HTTPConnection"]).HTTPConnection(
        "127.0.0.1", port, timeout=timeout
    )
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        return response.status, raw
    finally:
        conn.close()


class Runner:
    def __init__(self):
        self.results = []
        self.count = 0
        self.started = time.time()

    def case(self, group: str, name: str, fn=None, severity: str = "P1"):
        if fn is None:
            def decorator(func):
                self.case(group, name, func, severity=severity)
                return func
            return decorator
        self.count += 1
        start = time.perf_counter()
        try:
            detail = fn()
            status = "INFO" if severity == "INFO" else "PASS"
            actual = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        except AssertionError as exc:
            status = "FAIL"
            actual = str(exc) or "assertion failed"
        except Exception as exc:  # noqa: BLE001
            status = "ERROR"
            actual = f"{type(exc).__name__}: {exc}"
            traceback.print_exc()
        self.results.append(
            {
                "id": self.count,
                "group": group,
                "name": name,
                "status": status,
                "severity": severity,
                "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                "actual": actual,
            }
        )
        mark = {"PASS": "✓", "FAIL": "✗", "ERROR": "!", "INFO": "ℹ"}[status]
        print(f"{mark} [{group}] {name} ({self.results[-1]['duration_ms']} ms){'' if status == 'PASS' else ' -> ' + actual}")

    def info(self, group: str, name: str, detail: str):
        self.results.append(
            {
                "id": None,
                "group": group,
                "name": name,
                "status": "INFO",
                "severity": "INFO",
                "duration_ms": 0,
                "actual": detail,
            }
        )
        print(f"ℹ [{group}] {name}: {detail}")

    def summary(self):
        counts = {}
        for item in self.results:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        return {
            "total": len([item for item in self.results if item["status"] != "INFO"]),
            "counts": counts,
            "duration_seconds": round(time.time() - self.started, 2),
        }


class QAServer:
    def __init__(self, data_dir: str, log_path: str, port: int | None = None):
        self.data_dir = data_dir
        self.log_path = log_path
        self.port = port or free_port()
        self.proc = None
        self.log_file = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        env = os.environ.copy()
        for key in (
            "QWQ_AUTH_DISABLED",
            "QWQ_PUBLIC_URL",
            "QWQ_COOKIE_SECURE",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
        ):
            env.pop(key, None)
        env.update(
            {
                "QWQ_DATA_DIR": self.data_dir,
                "APP_MASTER_KEY": "0123456789abcdef" * 4,
                "QWQ_LLM_API_KEY": "sk-env-should-not-be-inherited",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
                # QA connects directly from loopback: forwarded headers must not be trusted.
                "QWQ_TRUSTED_PROXIES": "",
                "PYTHONUNBUFFERED": "1",
            }
        )
        self.log_file = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "src/web/server.py", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(ROOT),
            env=env,
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("QA server exited early; see " + self.log_path)
            try:
                status, _, _ = Client(self.base).request("GET", "/api/auth/status", timeout=3)
                if status in (200, 401):
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise RuntimeError("QA server did not become ready")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.log_file:
            self.log_file.close()
            self.log_file = None


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# ---------------------------------------------------------------------------
# Main test suite
# ---------------------------------------------------------------------------

def run_tests(runner: Runner, data_dir: str, mock_port: int, server_log: str):
    server = QAServer(data_dir, server_log)
    server.start()
    owner = None
    owner_token = ""
    owner_id = None
    members = {}

    def api(client, method, path, payload=None, headers=None, raw=None):
        status, data, response_headers = client.json(
            method, path, payload, headers=headers, raw=raw
        )
        return status, data, response_headers

    def assert_ok(status, data, message=""):
        assert status == 200 and data.get("ok") is True, f"{message} status={status} data={data}"

    def create_invite(**overrides):
        payload = {
            "max_uses": 1,
            "expires_days": 7,
            "daily_generations": 50,
            "daily_runs": 50,
            "max_workflows": 50,
        }
        payload.update(overrides)
        status, data, _ = api(owner, "POST", "/api/admin/invites", payload)
        assert_ok(status, data, "create invoice")
        return data["invite"]

    def register(invite_code: str, username: str, password: str = DEFAULT_PASSWORD):
        client = Client(server.base)
        status, data, headers = client.json(
            "POST",
            "/api/auth/register",
            {"invite": invite_code, "username": username, "password": password},
        )
        token = extract_session_cookie(headers)
        if status == 200 and token:
            client.token = token
        return status, data, client

    def login(client, username, password, headers=None):
        return client.login(username, password, headers=headers)

    # --- A. first run / auth ------------------------------------------------
    @runner.case("A 初始化与会话", "首次运行需要创建管理员")
    def _():
        status, data, _ = api(Client(server.base), "GET", "/api/auth/status")
        assert status == 200, status
        assert data.get("auth_enabled") is True
        assert data.get("needs_setup") is True
        assert data.get("authenticated") is False
        return "needs_setup=true, authenticated=false"

    @runner.case("A 初始化与会话", "未登录访问首页跳转 /setup")
    def _():
        status, headers_out, body = Client(server.base).request("GET", "/")
        assert status in (301, 302), status
        assert headers_out.get("Location") == "/setup", headers_out.get("Location")
        return f"HTTP {status} -> {headers_out.get('Location')}"

    @runner.case("A 初始化与会话", "非法用户名/弱密码被拒绝")
    def _():
        c = Client(server.base)
        status1, data1, _ = c.json(
            "POST", "/api/auth/setup", {"username": "bad name", "password": OWNER_PASSWORD}
        )
        assert status1 == 400 and data1.get("ok") is False, (status1, data1)
        status2, data2, _ = c.json(
            "POST", "/api/auth/setup", {"username": OWNER, "password": "short"}
        )
        assert status2 == 400 and data2.get("ok") is False, (status2, data2)
        return "username/password validation rejected"

    @runner.case("A 初始化与会话", "管理员创建、会话 Cookie 与初始状态")
    def _():
        nonlocal owner, owner_token, owner_id
        owner = Client(server.base)
        status, data, headers_out = owner.json(
            "POST", "/api/auth/setup", {"username": OWNER, "password": OWNER_PASSWORD}
        )
        assert_ok(status, data, "setup")
        assert data["user"]["role"] == "owner"
        owner_id = data["user"]["id"]
        owner_token = extract_session_cookie(headers_out)
        assert owner_token, "missing session cookie"
        owner.token = owner_token
        cookie = headers_out.get("Set-Cookie", "")
        for flag in ("HttpOnly", "SameSite=Lax"):
            assert flag in cookie, cookie
        assert "Secure" not in cookie, "plain HTTP login should not set Secure by default"
        status, data, _ = api(owner, "GET", "/api/auth/status")
        assert data["authenticated"] is True and data["user"]["role"] == "owner"
        return f"owner id={owner_id}, cookie HttpOnly+SameSite=Lax"

    @runner.case("A 初始化与会话", "重复初始化被拒绝")
    def _():
        status, data, _ = api(
            Client(server.base),
            "POST",
            "/api/auth/setup",
            {"username": "second_owner", "password": OWNER_PASSWORD},
        )
        assert status == 400 and data.get("ok") is False, (status, data)
        return "second setup rejected"

    @runner.case("A 初始化与会话", "登录成功/错误密码/未知用户")
    def _():
        c = Client(server.base)
        status, data, _ = c.login(OWNER, "wrong-password")
        assert status == 401, (status, data)
        status, data, _ = c.login("no_such_user_qa", "whatever-password")
        assert status == 401, (status, data)
        c2 = Client(server.base)
        status, data, _ = c2.login(OWNER, OWNER_PASSWORD)
        assert status == 200 and data["user"]["role"] == "owner", (status, data)
        assert c2.token, "login did not return session"
        return "login 200; wrong/unknown credentials 401"

    @runner.case("A 初始化与会话", "HTTPS 转发下 Cookie 带 Secure")
    def _():
        c = Client(server.base)
        status, data, headers_out = c.login(
            OWNER, OWNER_PASSWORD, headers={"X-Forwarded-Proto": "https"}
        )
        assert status == 200, (status, data)
        cookie = headers_out.get("Set-Cookie", "")
        assert "Secure" in cookie, cookie
        assert "HttpOnly" in cookie and "SameSite=Lax" in cookie, cookie
        return "Secure+HttpOnly+SameSite=Lax"

    @runner.case("A 初始化与会话", "受保护页面/API 需要登录")
    def _():
        c = Client(server.base)
        status, _, _ = c.request("GET", "/api/workflows")
        assert status == 401, status
        status, headers_out, _ = c.request("GET", "/")
        assert status == 302 and headers_out.get("Location") == "/login", (status, headers_out.get("Location"))
        return "API 401, page 302 -> /login"

    @runner.case("A 初始化与会话", "跨站 Origin 被拒绝，同源 Origin 允许")
    def _():
        status, data, _ = api(
            owner,
            "POST",
            "/api/settings",
            {"max_tokens": 1024},
            headers={"Origin": "https://evil.example"},
        )
        assert status == 403, (status, data)
        origin = server.base
        status, data, _ = api(
            owner,
            "POST",
            "/api/settings",
            {"max_tokens": 1024},
            headers={"Origin": origin},
        )
        assert status == 200 and data.get("ok") is True, (status, data)
        return "cross-origin 403; same-origin 200"

    @runner.case("A 初始化与会话", "退出后旧会话失效")
    def _():
        c = Client(server.base)
        status, _, _ = c.login(OWNER, OWNER_PASSWORD)
        assert status == 200
        old_token = c.token
        status, data, _ = api(c, "POST", "/api/auth/logout", {})
        assert status == 200 and data.get("ok") is True
        old = Client(server.base, token=old_token)
        status, data, _ = api(old, "GET", "/api/settings")
        assert status == 401, (status, data)
        status, data, _ = api(old, "GET", "/api/auth/status")
        assert status == 200 and data.get("authenticated") is False
        return "old session rejected after logout"

    @runner.case("A 初始化与会话", "登录失败限流与管理员解锁")
    def _():
        invite = create_invite(max_uses=1)
        status, data, lock_user = register(invite["code"], "qa_lock")
        assert status == 200, data
        lock_id = data["user"]["id"]
        ip = {"X-Forwarded-For": "203.0.113.77"}
        wrong = {"username": "qa_lock", "password": "wrong-password"}
        for _ in range(5):
            status, data, _ = Client(server.base).json("POST", "/api/auth/login", wrong, headers=ip)
            assert status == 401, (status, data)
        status, data, _ = Client(server.base).json("POST", "/api/auth/login", wrong, headers=ip)
        assert status == 429 and data.get("retry_after_seconds", 0) > 0, (status, data)
        status, data, _ = api(owner, "POST", f"/api/admin/users/{lock_id}", {"unlock_login": True})
        assert status == 200 and data.get("unlocked", 0) >= 1, (status, data)
        # Correct password on the previously-limited IP after admin unlock.
        status, data, _ = Client(server.base).login("qa_lock", DEFAULT_PASSWORD, headers=ip)
        assert status == 200 and data.get("ok") is True, (status, data)
        return "5 failures -> 429; admin unlock -> login 200"

    # --- B. invites ---------------------------------------------------------
    invites = {}

    @runner.case("B 邀请与注册", "创建邀请并返回邀请列表")
    def _():
        invite = create_invite(max_uses=2, expires_days=7, daily_generations=17, daily_runs=19, max_workflows=21)
        invites["main"] = invite
        assert invite["role"] == "member" and invite["max_uses"] == 2
        assert len(invite["code"]) >= 20
        assert invite["quota"] == {"daily_generations": 17, "daily_runs": 19, "max_workflows": 21}
        status, data, _ = api(owner, "GET", "/api/admin/invites")
        assert status == 200 and data["invites"]
        assert data["invite_base_url"].startswith("http://127.0.0.1:"), data["invite_base_url"]
        assert "回环" in data["invite_warning"], data["invite_warning"]
        return f"invite={invite['code'][:8]}… base={data['invite_base_url']}"

    @runner.case("B 邀请与注册", "邀请注册两个成员并消耗次数")
    def _():
        status, data, alice = register(invites["main"]["code"], "qa_alice")
        assert status == 200 and data["user"]["role"] == "member", (status, data)
        members["alice"] = (alice, data["user"])
        status, data, bob = register(invites["main"]["code"], "qa_bob")
        assert status == 200, data
        members["bob"] = (bob, data["user"])
        status, data, _ = api(owner, "GET", "/api/admin/invites")
        row = next(item for item in data["invites"] if item["code"] == invites["main"]["code"])
        assert row["uses"] == 2 and row["active"] is False, row
        return "alice+bob registered; invite exhausted"

    @runner.case("B 邀请与注册", "次数用尽后注册被拒绝")
    def _():
        status, data, _ = register(invites["main"]["code"], "qa_third")
        assert status == 400 and data.get("ok") is False, (status, data)
        return "third registration rejected"

    @runner.case("B 邀请与注册", "普通成员不能访问管理员接口")
    def _():
        alice, _ = members["alice"]
        status, data, _ = api(alice, "GET", "/api/admin/users")
        assert status == 403, (status, data)
        status, data, _ = api(alice, "GET", "/api/admin/invites")
        assert status == 403, (status, data)
        status, headers_out, _ = alice.request("GET", "/admin")
        assert status == 302 and headers_out.get("Location") == "/", (status, headers_out.get("Location"))
        return "admin APIs 403; /admin redirects to /"

    @runner.case("B 邀请与注册", "无效邀请码、短密码会被拒绝")
    def _():
        status, data, _ = register("not-a-real-invite", "qa_invalid")
        assert status == 400, (status, data)
        invite = create_invite(max_uses=1)
        status, data, _ = register(invite["code"], "qa_short", "short")
        assert status == 400, (status, data)
        return "invalid invite and short password rejected"

    @runner.case("B 邀请与注册", "重复用户名不消耗邀请次数")
    def _():
        invite = create_invite(max_uses=1)
        status, data, _ = register(invite["code"], "qa_alice")
        assert status == 400, (status, data)
        status, data, _ = register(invite["code"], "qa_after_duplicate")
        assert status == 200, (status, data)
        return "duplicate username 400; invite still usable"

    @runner.case("B 邀请与注册", "撤销和过期的邀请不可用")
    def _():
        invite = create_invite(max_uses=1)
        status, data, _ = api(owner, "DELETE", "/api/admin/invites/" + invite["code"])
        assert status == 200 and data.get("ok") is True, (status, data)
        status, data, _ = register(invite["code"], "qa_revoked")
        assert status == 400, (status, data)
        expired = create_invite(max_uses=1, expires_days=1)
        db = sqlite3.connect(Path(data_dir) / "qwq.db")
        past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
        db.execute("UPDATE invites SET expires_at = ? WHERE code = ?", (past, expired["code"]))
        db.commit()
        db.close()
        status, data, _ = register(expired["code"], "qa_expired")
        assert status == 400, (status, data)
        return "revoked and expired invites rejected"

    @runner.case("B 邀请与注册", "用户名控制字符校验（安全边界）")
    def _():
        invite = create_invite(max_uses=1)
        status, data, _ = register(invite["code"], "qa_bad\u0001name")
        assert status == 400, f"control-char username accepted: {status} {data}"
        return "control-char username rejected"

    # --- C. isolation -------------------------------------------------------
    @runner.case("C 用户隔离", "环境变量 API Key 不会被登录用户继承")
    def _():
        invite = create_invite(max_uses=1)
        status, data, user = register(invite["code"], "qa_offline")
        assert status == 200, data
        members["offline"] = (user, data["user"])
        status, data, _ = api(user, "GET", "/api/health")
        assert status == 200 and data["mode"] == "offline-demo", data
        assert data["llm_configured"] is False, data
        status, data, _ = api(user, "GET", "/api/settings")
        assert status == 200 and data["api_key_configured"] is False, data
        return "env key not inherited; offline-demo"

    @runner.case("C 用户隔离", "设置保存/模型预设/连接测试")
    def _():
        status, data, _ = api(
            owner,
            "POST",
            "/api/settings",
            {
                "api_key": "sk-mock-key",
                "base_url": f"http://127.0.0.1:{mock_port}/v1/chat/completions",
                "model": MOCK_MODEL,
                "max_tokens": 2048,
                "temperature": None,
            },
        )
        assert status == 200 and data.get("ok") is True, (status, data)
        assert data["api_key_configured"] is True and "api_key" not in data, data
        assert data["base_url"] == f"http://127.0.0.1:{mock_port}/v1", data["base_url"]
        assert data.get("providers"), "providers missing"
        status, data, _ = api(owner, "GET", "/api/settings")
        assert status == 200 and data["api_key_configured"] is True and data["model"] == MOCK_MODEL
        status, data, _ = api(
            owner, "POST", "/api/settings/test", {"api_key": "sk-mock-key", "base_url": data["base_url"], "model": MOCK_MODEL}
        )
        assert status == 200 and MOCK_MODEL in data.get("models", []), (status, data)
        return "settings saved; /settings/test returned the configured model"

    @runner.case("C 用户隔离", "设置参数校验（URL、模型、数值范围）")
    def _():
        cases = [
            {"base_url": "ftp://example.com"},
            {"model": "bad model with space"},
            {"max_tokens": 0},
            {"temperature": 3.0},
            {"timeout": 0},
            {"read_timeout": 0},
        ]
        for payload in cases:
            status, data, _ = api(owner, "POST", "/api/settings", payload)
            assert status == 400 and data.get("ok") is False, (payload, status, data)
        return "6 invalid settings payloads rejected"

    @runner.case("C 用户隔离", "每用户设置隔离且管理员接口不泄露密钥")
    def _():
        alice, alice_user = members["alice"]
        status, data, _ = api(alice, "GET", "/api/settings")
        assert status == 200 and data["api_key_configured"] is False, data
        assert data["model"] != MOCK_MODEL, data
        status, data, _ = api(
            alice,
            "POST",
            "/api/settings",
            {"api_key": "sk-alice-secret-123456", "base_url": "https://api.example.com/v1", "model": "alice-model"},
        )
        assert status == 200, data
        status, owner_data, _ = api(owner, "GET", "/api/settings")
        assert owner_data["model"] == MOCK_MODEL, owner_data
        status, bob_settings, _ = api(members["bob"][0], "GET", "/api/settings")
        assert bob_settings["model"] != "alice-model" and bob_settings["api_key_configured"] is False
        status, users, _ = api(owner, "GET", "/api/admin/users")
        text = json.dumps(users, ensure_ascii=False)
        assert "password_hash" not in text and "sk-alice-secret" not in text and "api_key" not in text, "admin leak"
        return "owner/alice/bob settings isolated; no secrets in admin API"

    @runner.case("C 用户隔离", "工作流按用户隔离、同 ID 互不覆盖")
    def _():
        owner_wf = offline_demo_workflow("owner isolated flow")
        owner_wf["id"] = "wf_shared_id"
        status, data, _ = api(owner, "POST", "/api/workflows", {"workflow": owner_wf, "requirement": "owner"})
        assert status == 200, data
        alice, _ = members["alice"]
        status, data, _ = api(alice, "GET", "/api/workflows")
        assert status == 200 and all(item["id"] != "wf_shared_id" for item in data["workflows"]), data
        status, data, _ = api(alice, "GET", "/api/workflows/wf_shared_id")
        assert status == 404, (status, data)
        alice_wf = offline_demo_workflow("alice isolated flow")
        alice_wf["id"] = "wf_shared_id"
        alice_wf["name"] = "ALICE VERSION"
        status, data, _ = api(alice, "POST", "/api/workflows", {"workflow": alice_wf, "requirement": "alice"})
        assert status == 200, data
        status, owner_loaded, _ = api(owner, "GET", "/api/workflows/wf_shared_id")
        assert status == 200 and owner_loaded["workflow"]["name"] != "ALICE VERSION", owner_loaded
        status, alice_loaded, _ = api(alice, "GET", "/api/workflows/wf_shared_id")
        assert status == 200 and alice_loaded["workflow"]["name"] == "ALICE VERSION", alice_loaded
        return "same workflow id isolated per user"

    # --- D. generation / run ------------------------------------------------
    @runner.case("D 生成与运行", "离线成员生成可用且校验通过")
    def _():
        offline, _ = members["offline"]
        status, data, _ = api(offline, "POST", "/api/generate", {"requirement": "设计一个反馈分析工作流"})
        assert status == 200 and data.get("ok") is True, (status, data)
        assert data["mode"] == "offline-demo", data
        assert data["validation"]["is_valid"] is True, data
        assert "ai_usage" in data and data["ai_usage"].get("calls") == 0, data.get("ai_usage")
        return f"mode=offline-demo attempts={data['attempts']} nodes={len(data['workflow']['nodes'])}"

    @runner.case("D 生成与运行", "配置 mock LLM 后生成走模型并消耗配额")
    def _():
        before = api(owner, "GET", "/api/auth/status")[1]["user"]["usage_today"]["generations"]
        status, data, _ = api(owner, "POST", "/api/generate", {"requirement": "生成一个测试工作流"})
        assert status == 200 and data.get("ok") is True, (status, data)
        assert data["mode"] == "llm" and data["validation"]["is_valid"] is True, data
        assert MOCK_STATS["chat"] > 0, MOCK_STATS
        usage = data.get("ai_usage") or {}
        assert usage.get("calls", 0) >= 1, usage
        assert usage.get("currency") == "CNY" and usage.get("cost_total", 0) > 0, usage
        first_call = (usage.get("records") or [{}])[0]
        assert first_call.get("label") == "生成工作流", first_call
        after = api(owner, "GET", "/api/auth/status")[1]["user"]["usage_today"]["generations"]
        assert after == before + 1, (before, after)
        return f"mode=llm attempts={data['attempts']} usage {before}->{after} cost={usage.get('cost_total')} CNY"

    @runner.case("D 生成与运行", "流式生成事件（status/token/result）")
    def _():
        status, content_type, raw = owner.sse("/api/generate/stream", {"requirement": "流式生成测试"})
        assert status == 200 and "text/event-stream" in content_type, (status, content_type)
        frames = parse_sse(raw)
        events = [event for event, _ in frames]
        assert "status" in events and "token" in events and "result" in events, events
        result = next(data for event, data in frames if event == "result")
        assert result.get("ok") is True and result["validation"]["is_valid"] is True, result
        assert result.get("ai_usage", {}).get("calls", 0) >= 1, result.get("ai_usage")
        assert result["ai_usage"].get("cost_total", 0) > 0, result["ai_usage"]
        return f"events={sorted(set(events))} tokens={events.count('token')} cost={result['ai_usage'].get('cost_total')}"

    @runner.case("D 生成与运行", "模型返回非法工作流时校验失败且重试")
    def _():
        status, data, _ = api(owner, "POST", "/api/generate", {"requirement": "FORCE_INVALID_WORKFLOW"})
        assert status == 200, (status, data)
        assert data.get("ok") is False and data["validation"]["is_valid"] is False, data
        assert data["attempts"] == 2, data.get("attempts")
        return f"invalid workflow rejected after {data['attempts']} attempts (HTTP 200 ok=false)"

    @runner.case("D 生成与运行", "生成需求长度/空值校验")
    def _():
        status, data, _ = api(owner, "POST", "/api/generate", {"requirement": ""})
        assert status == 400, (status, data)
        status, data, _ = api(owner, "POST", "/api/generate", {"requirement": "x" * 4001})
        assert status == 400, (status, data)
        return "empty and >4000-char requirements rejected"

    @runner.case("D 生成与运行", "离线成员运行工作流且执行上下文校验通过")
    def _():
        offline, _ = members["offline"]
        workflow = offline_demo_workflow("run offline")
        status, data, _ = api(offline, "POST", "/api/run", {"workflow": workflow, "inputs": {"requirement": "run"}})
        assert status == 200 and data.get("ok") is True, (status, data)
        assert data["execution_mode"] == "offline-demo", data["execution_mode"]
        assert data["context_validation"]["is_valid"] is True, data["context_validation"]
        assert data["context"]["status"] == "succeeded", data["context"]["status"]
        return f"execution_mode=offline-demo, context={data['context']['status']}"

    @runner.case("D 生成与运行", "配置 mock LLM 后运行走模型")
    def _():
        workflow = offline_demo_workflow("run llm")
        status, data, _ = api(owner, "POST", "/api/run", {"workflow": workflow, "inputs": {"requirement": "run"}})
        assert status == 200 and data.get("ok") is True, (status, data)
        assert data["execution_mode"] == "llm", data["execution_mode"]
        assert data["context_validation"]["is_valid"] is True, data["context_validation"]
        assert data["context"]["status"] == "succeeded", data["context"]["status"]
        usage = data.get("ai_usage") or {}
        assert usage.get("calls", 0) >= 1 and usage.get("cost_total", 0) > 0, usage
        assert any((item.get("label") or "").startswith("节点：") for item in usage.get("records", [])), usage
        return "execution_mode=llm, calls=" + str(usage.get("calls")) + " cost=" + str(usage.get("cost_total"))

    @runner.case("D 生成与运行", "流式运行产生节点 token 事件")
    def _():
        workflow = offline_demo_workflow("run stream")
        status, content_type, raw = owner.sse(
            "/api/run/stream", {"workflow": workflow, "inputs": {"requirement": "run"}}
        )
        assert status == 200 and "text/event-stream" in content_type, (status, content_type)
        frames = parse_sse(raw)
        events = [event for event, _ in frames]
        assert "result" in events, events
        assert any(event == "node_token" for event in events), "missing node_token events"
        result = next(data for event, data in frames if event == "result")
        assert result.get("ok") is True and result["context_validation"]["is_valid"] is True, result
        assert result.get("ai_usage", {}).get("calls", 0) >= 1, result.get("ai_usage")
        return f"events={sorted(set(events))}, tokens={events.count('node_token')}, cost={result['ai_usage'].get('cost_total')}"

    @runner.case("D 生成与运行", "非法工作流不能运行")
    def _():
        status, data, _ = api(
            owner, "POST", "/api/run", {"workflow": {"id": "bad", "name": "bad", "version": "0.2.0"}, "inputs": {}}
        )
        assert status == 400 and data.get("ok") is False, (status, data)
        return "invalid workflow 400"

    @runner.case("D 生成与运行", "http_get 内网/回环地址被阻止")
    def _():
        workflow = {
            "id": "wf_ssrf_qa",
            "name": "ssrf",
            "version": "0.2.0",
            "nodes": [
                {
                    "id": "fetch",
                    "type": "tool",
                    "name": "Fetch local",
                    "config": {"tool_name": "http_get", "url": "http://127.0.0.1:80/"},
                    "output_schema": [{"name": "text", "type": "string"}],
                }
            ],
            "connections": [],
        }
        status, data, _ = api(owner, "POST", "/api/run", {"workflow": workflow, "inputs": {}})
        assert status == 200, (status, data)
        assert data["context"]["status"] == "failed", data
        attempt = data["context"]["node_results"]["fetch"]["attempts"][0]
        assert attempt["error"]["code"] == "SSRF_BLOCKED", attempt
        return "context failed with SSRF_BLOCKED"

    @runner.case("D 生成与运行", "validate 接口对合法/非法工作流返回正确结果")
    def _():
        workflow = offline_demo_workflow("validate")
        status, data, _ = api(owner, "POST", "/api/validate", {"workflow": workflow})
        assert status == 200 and data["validation"]["is_valid"] is True, data
        bad = {"id": "x", "name": "x", "version": "0.2.0", "nodes": [], "connections": []}
        status, data, _ = api(owner, "POST", "/api/validate", {"workflow": bad})
        assert status == 200 and data["validation"]["is_valid"] is False, data
        return "valid=true; invalid=false"

    @runner.case("D 生成与运行", "设置测试接口对错误/缺失 Key 报错")
    def _():
        status, data, _ = api(owner, "POST", "/api/settings/test", {"api_key": "sk-wrong-key"})
        assert status == 502 and data.get("ok") is False, (status, data)
        status, data, _ = api(Client(server.base), "GET", "/api/health")
        assert status == 401, "health should require auth"
        return "wrong key 502; unauthenticated health 401"

    # --- E. workflow storage / quota / race ---------------------------------
    @runner.case("E 工作流与配额", "保存/列表/读取/删除工作流")
    def _():
        workflow = offline_demo_workflow("saved qa")
        workflow["id"] = "wf_save_qa"
        status, data, _ = api(owner, "POST", "/api/workflows", {"workflow": workflow, "requirement": "saved"})
        assert status == 200 and data.get("ok") is True, (status, data)
        status, data, _ = api(owner, "GET", "/api/workflows")
        assert any(item["id"] == "wf_save_qa" for item in data["workflows"]), data
        status, data, _ = api(owner, "GET", "/api/workflows/wf_save_qa")
        assert status == 200 and data["workflow"]["id"] == "wf_save_qa", data
        status, data, _ = api(owner, "DELETE", "/api/workflows/wf_save_qa")
        assert status == 200 and data.get("ok") is True, (status, data)
        status, data, _ = api(owner, "GET", "/api/workflows/wf_save_qa")
        assert status == 404, (status, data)
        return "save/list/get/delete OK"

    @runner.case("E 工作流与配额", "非法工作流保存被拒绝")
    def _():
        bad = {"id": "wf_bad", "name": "bad", "version": "0.2.0", "nodes": [], "connections": []}
        status, data, _ = api(owner, "POST", "/api/workflows", {"workflow": bad})
        assert status == 400 and data.get("ok") is False, (status, data)
        return "invalid workflow save 400"

    @runner.case("E 工作流与配额", "路径穿越/非法工作流 ID 被拒绝")
    def _():
        for path in (
            "/api/workflows/..%2F..%2Fsettings",
            "/api/workflows/%2e%2e%2fsettings",
            "/api/workflows/no%2Fslashes",
        ):
            status, data, _ = api(owner, "GET", path)
            assert status in (400, 404), (path, status, data)
        status, data, _ = api(owner, "POST", "/api/workflows", {"workflow": offline_demo_workflow("x") | {"id": "../escape"}})
        assert status == 200, "safe workflow ID should be normalized, not traverse"
        # Cleanup the normalized workflow if it exists; verify no file outside workflows dir.
        assert not (Path(data_dir) / "users" / str(owner_id) / "escape.json").exists()
        return "traversal attempts do not escape per-user workflows dir"

    @runner.case("E 工作流与配额", "配额：生成/运行/保存工作流上限与管理员调整")
    def _():
        invite = create_invite(max_uses=1, daily_generations=0, daily_runs=0, max_workflows=1)
        status, data, quota_user = register(invite["code"], "qa_quota")
        assert status == 200, data
        quota_id = data["user"]["id"]
        members["quota"] = (quota_user, data["user"])
        wf1 = offline_demo_workflow("quota one")
        wf1["id"] = "wf_quota_one"
        status, data, _ = api(quota_user, "POST", "/api/workflows", {"workflow": wf1, "requirement": "quota"})
        assert status == 200, data
        wf2 = offline_demo_workflow("quota two")
        wf2["id"] = "wf_quota_two"
        status, data, _ = api(quota_user, "POST", "/api/workflows", {"workflow": wf2, "requirement": "quota"})
        assert status == 429 and data.get("quota_exceeded") is True, (status, data)
        wf1["name"] = "quota updated"
        status, data, _ = api(quota_user, "POST", "/api/workflows", {"workflow": wf1, "requirement": "update"})
        assert status == 200, "updating an existing workflow at quota should be allowed"
        status, data, _ = api(quota_user, "POST", "/api/generate", {"requirement": "x"})
        assert status == 429 and data.get("quota_exceeded") is True, (status, data)
        status, data, _ = api(quota_user, "POST", "/api/run", {"workflow": offline_demo_workflow("quota"), "inputs": {}})
        assert status == 429 and data.get("quota_exceeded") is True, (status, data)
        status, data, _ = api(owner, "POST", f"/api/admin/users/{quota_id}", {"daily_generations": 2, "daily_runs": 2, "max_workflows": 2})
        assert status == 200, data
        status, data, _ = api(quota_user, "POST", "/api/generate", {"requirement": "after adjust"})
        assert status == 200 and data.get("ok") is True, (status, data)
        status, data, _ = api(quota_user, "POST", "/api/workflows", {"workflow": wf2, "requirement": "after adjust"})
        assert status == 200, data
        return "0 quotas block; admin adjustments apply; update-at-quota allowed"

    @runner.case("E 工作流与配额", "并发生成配额只会放行配额数量")
    def _():
        invite = create_invite(max_uses=1, daily_generations=5, daily_runs=5, max_workflows=20)
        status, data, race_user = register(invite["code"], "qa_race_gen")
        assert status == 200, data
        token = race_user.token
        payload = {"requirement": "race generation"}

        def one(_):
            status, raw = raw_http(server.port, "POST", "/api/generate", token=token, payload=payload)
            return status

        with ThreadPoolExecutor(max_workers=20) as pool:
            statuses = list(pool.map(one, range(20)))
        assert statuses.count(200) == 5, statuses
        assert statuses.count(429) == 15, statuses
        status, data, _ = api(race_user, "GET", "/api/auth/status")
        assert data["user"]["usage_today"]["generations"] == 5, data["user"]["usage_today"]
        return f"20 concurrent requests: 200×5, 429×15"

    @runner.case("E 工作流与配额", "并发邀请注册不会超发")
    def _():
        invite = create_invite(max_uses=3)
        code = invite["code"]

        def one(index):
            status, data, _ = register(code, f"qa_race_{index}")
            return status

        with ThreadPoolExecutor(max_workers=12) as pool:
            statuses = list(pool.map(one, range(12)))
        assert statuses.count(200) == 3, statuses
        assert all(item in (200, 400) for item in statuses), statuses
        status, data, _ = api(owner, "GET", "/api/admin/invites")
        row = next(item for item in data["invites"] if item["code"] == code)
        assert row["uses"] == 3, row
        return "12 concurrent registrations: 3 success, 9 rejected"

    @runner.case("E 工作流与配额", "普通负载：120 个并发列表请求")
    def _():
        def one(_):
            start = time.perf_counter()
            status, _ = raw_http(server.port, "GET", "/api/workflows", token=owner_token)
            return status, (time.perf_counter() - start) * 1000

        started = time.time()
        with ThreadPoolExecutor(max_workers=20) as pool:
            rows = list(pool.map(one, range(120)))
        statuses = [row[0] for row in rows]
        latencies = sorted(row[1] for row in rows)
        assert statuses.count(200) == 120, {code: statuses.count(code) for code in set(statuses)}
        p95 = latencies[int(len(latencies) * 0.95) - 1]
        assert p95 < 5000, p95
        return {"status_200": 120, "p95_ms": round(p95, 1), "elapsed_s": round(time.time() - started, 2)}

    # --- F. security boundaries / persistence --------------------------------
    @runner.case("F 安全边界与持久化", "请求体大小/格式/未知路由")
    def _():
        status, data, _ = api(owner, "GET", "/api/does-not-exist")
        assert status == 404 and data.get("ok") is False, (status, data)
        status, data, _ = api(owner, "POST", "/api/does-not-exist", {})
        assert status == 404, (status, data)
        status, data, _ = api(owner, "DELETE", "/api/does-not-exist")
        assert status == 404, (status, data)
        status, data, _ = api(owner, "POST", "/api/settings", raw="{not json")
        assert status == 400, (status, data)
        status, data, _ = api(owner, "POST", "/api/settings", raw=json.dumps({"x": "y" * (17 * 1024)}))
        assert status == 400, (status, data)
        status, data, _ = api(owner, "DELETE", "/api/workflows/..%2Fsettings")
        assert status in (404, 400), (status, data)
        return "bad JSON/oversized/unknown routes rejected"

    @runner.case("F 安全边界与持久化", "密码和会话令牌只保存哈希")
    def _():
        db = sqlite3.connect(Path(data_dir) / "qwq.db")
        rows = db.execute("SELECT username, password_hash FROM users").fetchall()
        assert rows and all(row[1].startswith("pbkdf2_sha256$") for row in rows), rows[:2]
        assert all(OWNER_PASSWORD not in row[1] for row in rows)
        session_hashes = [row[0] for row in db.execute("SELECT token_hash FROM sessions").fetchall()]
        assert session_hashes and owner_token not in session_hashes
        db.close()
        return "PBKDF2 hashes; raw session token not in DB"

    @runner.case("F 安全边界与持久化", "每用户文件权限 0700/0600")
    def _():
        user_root = Path(data_dir) / "users" / str(owner_id)
        settings = user_root / "settings.json"
        workflows_dir = user_root / "workflows"
        workflow = offline_demo_workflow("permissions")
        workflow["id"] = "wf_perm"
        status, data, _ = api(owner, "POST", "/api/workflows", {"workflow": workflow, "requirement": "perm"})
        assert status == 200, data
        workflow_file = next(iter(workflows_dir.glob("*.json")), None)
        assert workflow_file is not None, "no workflow file"
        checks = {
            "settings_dir": user_root,
            "settings_file": settings,
            "workflows_dir": workflows_dir,
            "workflow_file": workflow_file,
            "db": Path(data_dir) / "qwq.db",
        }
        for label, path in checks.items():
            mode = path.stat().st_mode & 0o777
            if label.endswith("_dir"):
                assert mode & 0o077 == 0, (label, oct(mode))
            else:
                assert mode & 0o077 == 0, (label, oct(mode))
        return "per-user files and DB are private (group/other bits clear)"

    @runner.case("F 安全边界与持久化", "伪造 X-Forwarded-For 不能绕过登录限流", severity="P1")
    def _():
        invite = create_invite(max_uses=1)
        status, data, user = register(invite["code"], "qa_ratelimit_spoof")
        assert status == 200, data
        wrong = {"username": "qa_ratelimit_spoof", "password": "wrong-password"}
        for index in range(5):
            status, _, _ = Client(server.base).json(
                "POST", "/api/auth/login", wrong, headers={"X-Forwarded-For": f"198.51.100.{index + 1}"}
            )
            assert status == 401, (index, status)
        status, data, _ = Client(server.base).json(
            "POST", "/api/auth/login", wrong, headers={"X-Forwarded-For": "198.51.100.250"}
        )
        assert status == 429, f"unexpected status {status}: {data}"
        return "rotating X-Forwarded-For from a direct client still hit 429 on attempt 6"

    @runner.case("F 安全边界与持久化", "服务重启后会话、用户、设置、工作流仍存在")
    def _():
        nonlocal server
        # Create a durable workflow and ensure the owner session remains usable.
        workflow = offline_demo_workflow("persistence")
        workflow["id"] = "wf_persist_qa"
        status, data, _ = api(owner, "POST", "/api/workflows", {"workflow": workflow, "requirement": "persist"})
        assert status == 200, data
        server.stop()
        restarted = QAServer(data_dir, server_log)
        restarted.start()
        server = restarted
        owner.base = server.base
        old = Client(server.base, token=owner_token)
        status, data, _ = api(old, "GET", "/api/auth/status")
        assert status == 200 and data["authenticated"] is True and data["user"]["username"] == OWNER, data
        status, workflows, _ = api(old, "GET", "/api/workflows")
        assert status == 200 and any(item["id"] == "wf_persist_qa" for item in workflows["workflows"]), workflows
        status, settings, _ = api(old, "GET", "/api/settings")
        assert status == 200 and settings["api_key_configured"] is True and settings["model"] == MOCK_MODEL, settings
        status, users, _ = api(old, "GET", "/api/admin/users")
        assert status == 200 and len(users["users"]) >= 5, users
        return "session+user+settings+workflow survived restart"

    # Keep one last simple check that server is healthy after all load.
    @runner.case("F 安全边界与持久化", "负载测试后服务仍健康")
    def _():
        status, data, _ = api(Client(server.base), "GET", "/api/auth/status")
        assert status == 200 and data.get("auth_enabled") is True, (status, data)
        return "auth status 200 after load"

    server.stop()
    log_text = Path(server_log).read_text(encoding="utf-8", errors="replace") if Path(server_log).exists() else ""
    tracebacks = log_text.count("Traceback")
    runner.info("F 安全边界与持久化", "服务器日志异常统计", f"Traceback 出现 {tracebacks} 次; 日志 {len(log_text)} 字符")
    if tracebacks:
        runner.results.append({
            "id": None,
            "group": "F 安全边界与持久化",
            "name": "服务器日志存在 Traceback",
            "status": "FAIL",
            "severity": "P1",
            "duration_ms": 0,
            "actual": f"{tracebacks} traceback(s) in {server_log}",
        })
    server.stop()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", default=os.environ.get("QWQ_QA_RUN_DIR", ""))
    args = parser.parse_args()
    run_dir = Path(args.run_dir) if args.run_dir else ROOT / "qa" / "runs" / datetime.now().strftime("run-%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    data_dir = tempfile.mkdtemp(prefix="qwq-qa-data-")
    log_path = str(run_dir / "server.log")
    mock_server, mock_port = start_mock_llm()
    runner = Runner()
    print(f"QA data dir: {data_dir}")
    print(f"Mock LLM: http://127.0.0.1:{mock_port}/v1")
    try:
        # run_tests embeds its own restart sequence; its server uses this temp dir.
        run_tests(runner, data_dir, mock_port, log_path)
    finally:
        mock_server.shutdown()
        mock_server.server_close()
    summary = runner.summary()
    payload = {
        "suite": "QwQ API / 安全 / 并发 QA",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "mock_stats": MOCK_STATS,
        "results": runner.results,
        "data_dir": data_dir,
    }
    (run_dir / "api_results.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False))
    print("Results:", run_dir / "api_results.json")
    return 0 if not summary["counts"].get("FAIL") and not summary["counts"].get("ERROR") else 1


if __name__ == "__main__":
    raise SystemExit(main())
