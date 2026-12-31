#!/usr/bin/env python3
"""Minimal QwQ web/CLI application.

Usage:
    python3 src/web/server.py                 # serve http://127.0.0.1:8765
    python3 src/web/server.py --port 9000
    python3 src/web/server.py --cli "需求..."  # terminal one-shot mode

Environment:
    QWQ_LLM_API_KEY (or MOONSHOT_API_KEY / MOONSHOTAI_CN_API_KEY)
    QWQ_LLM_BASE_URL  (default https://api.moonshot.cn/v1)
    QWQ_LLM_MODEL     (default kimi-k3)
    QWQ_LLM_TIMEOUT   (overall stream deadline in seconds, default 600)
    QWQ_LLM_READ_TIMEOUT (per-read idle timeout in seconds, default 60)
    QWQ_LLM_CAFILE    (optional custom CA bundle; certifi is used when present)

Without an API key the app still runs and clearly marks its output as an
offline demo workflow.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import os
import socket
import sqlite3
import sys
import threading
import time
import traceback
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import (  # noqa: E402
    LLMRequestError,
    agent_from_env,
    llm_callable_from_env,
    llm_env_settings,
    llm_stream_callable_from_env,
    llm_stream_events_callable_from_env,
    normalize_base_url,
    offline_chat_completion,
    probe_api_connection,
    public_llm_settings,
)
from src.core import accounts, credentials, mcp_client, net_guard  # noqa: E402
from src.core.executor import execute_workflow  # noqa: E402
from src.core.html_export import build_export_html, export_filename  # noqa: E402
from src.core.model_catalog import list_providers  # noqa: E402
from src.core.redaction import redact_payload, redact_text  # noqa: E402
from src.core.usage import provider_for_base_url, usage_context  # noqa: E402
from src.core.pipeline import (  # noqa: E402
    PipelineResult,
    generate_and_validate,
    generate_and_validate_stream,
)
from src.core.storage import (  # noqa: E402
    data_dir,
    delete_saved_workflow,
    list_saved_workflows,
    load_saved_settings,
    load_saved_workflow,
    migrate_legacy_data,
    reset_user_scope,
    saved_settings_lock,
    save_saved_settings,
    save_workflow,
    set_user_scope,
    user_data_dir,
    workflow_safe_id,
)
from src.validators.execution_context_validator import (  # noqa: E402
    validate_execution_context,
)
from src.validators.node_config_validator import validate_runtime_workflow  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 16 * 1024
MAX_RUN_BODY_BYTES = 512 * 1024
MAX_REQUIREMENT_CHARS = 4000

_PAGE_ROUTES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/try": "try.html",
    "/try.html": "try.html",
    "/workflows": "workflows.html",
    "/workflows.html": "workflows.html",
    "/settings": "settings.html",
    "/settings.html": "settings.html",
    "/admin": "admin.html",
    "/admin.html": "admin.html",
}
_AUTH_PAGES = {
    "/login": "login.html",
    "/login.html": "login.html",
    "/register": "register.html",
    "/register.html": "register.html",
    "/setup": "setup.html",
    "/setup.html": "setup.html",
}
_ADMIN_PAGES = {"/admin", "/admin.html"}
_ASSET_ROUTES = {
    "/app.js": "app.js",
    "/templates.js": "templates.js",
    "/common.js": "common.js",
    "/graph.js": "graph.js",
    "/mindmap.js": "mindmap.js",
    "/docx_export.js": "docx_export.js",
    "/try.js": "try.js",
    "/workflows.js": "workflows.js",
    "/settings.js": "settings.js",
    "/admin.js": "admin.js",
    "/auth.js": "auth.js",
    "/style.css": "style.css",
    "/mascot.png": "mascot.png",
}
_STATIC_ROUTES = {**_PAGE_ROUTES, **_AUTH_PAGES, **_ASSET_ROUTES}
_PUBLIC_POST_ROUTES = {
    "/api/auth/setup",
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/logout",
}
_SESSION_COOKIE = "qwq_session"
_SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    ("Content-Security-Policy", "frame-ancestors 'none'"),
)
_LOGIN_MAX_FAILURES = 5
_LOGIN_MAX_ACCOUNT_FAILURES = 20
_LOGIN_WINDOW_SECONDS = 900
_LOGIN_FAILURES: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()


class QwQHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True


_LOCAL_USER = {
    "id": 0,
    "username": "本地模式",
    "role": "owner",
    "is_active": True,
    "quota": {
        "daily_generations": 1_000_000,
        "daily_runs": 1_000_000,
        "max_workflows": 1_000_000,
    },
}


def clear_login_failures_for_username(username: str) -> int:
    """Drop all login-lockout records for one username. Returns the count."""
    suffix = "|" + str(username).strip().lower()
    with _LOGIN_LOCK:
        keys = [key for key in _LOGIN_FAILURES if key.endswith(suffix)]
        for key in keys:
            _LOGIN_FAILURES.pop(key, None)
    return len(keys)


def _public_payload(requirement: str, result: PipelineResult, duration_ms: float) -> dict:
    payload = result.to_payload()
    payload["ok"] = result.workflow is not None and result.is_valid
    payload["requirement"] = requirement
    payload["duration_ms"] = round(duration_ms, 1)
    return payload


def _print_redacted_exc() -> None:
    """Print a traceback after masking any accidental secret-like values."""
    sys.stderr.write(redact_text(traceback.format_exc()))


class QwQHandler(BaseHTTPRequestHandler):
    server_version = "QwQ-Minimal/0.2.0"
    # Keep-alive: every response sets Content-Length, and the SSE handlers
    # below mark themselves Connection: close, so persistent connections
    # are safe.
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        message = fmt % args
        sys.stderr.write("[qwq] %s - %s\n" % (self.address_string(), redact_text(message)))

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            self.close_connection = True

    # -- helpers ---------------------------------------------------------

    def _send_security_headers(self) -> None:
        for name, value in _SECURITY_HEADERS:
            self.send_header(name, value)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self._send_export_cors_headers(urlparse(self.path).path)
        self._send_pending_cookies()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        if status >= 400:
            payload = redact_payload(payload)
        self._send_bytes(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _send_static(self, path: Path) -> None:
        if not path.is_file():
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in (
            "application/javascript",
            "application/json",
        ):
            content_type += "; charset=utf-8"
        self._send_bytes(200, path.read_bytes(), content_type)

    # -- routes ----------------------------------------------------------

    # -- authentication / per-user scope --------------------------------

    def _auth_enabled(self) -> bool:
        return os.environ.get("QWQ_AUTH_DISABLED", "") != "1"

    def _cookie_secure(self) -> bool:
        if os.environ.get("QWQ_COOKIE_SECURE") == "1":
            return True
        if os.environ.get("QWQ_PUBLIC_URL", "").strip().lower().startswith("https://"):
            return True
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _queue_cookie(self, name: str, value: str, *, max_age: int | None = None) -> None:
        parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if self._cookie_secure():
            parts.append("Secure")
        self._pending_cookies.append("; ".join(parts))

    def _set_session_cookie(self, token: str) -> None:
        self._queue_cookie(_SESSION_COOKIE, token, max_age=accounts.SESSION_TTL_DAYS * 86400)

    def _clear_session_cookie(self) -> None:
        self._queue_cookie(_SESSION_COOKIE, "", max_age=0)

    def _send_pending_cookies(self) -> None:
        for cookie in self._pending_cookies:
            self.send_header("Set-Cookie", cookie)

    def _session_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(_SESSION_COOKIE)
        return morsel.value if morsel else None

    def _current_user(self) -> dict | None:
        if not self._auth_enabled():
            return dict(_LOCAL_USER)
        token = self._session_token()
        if not token:
            return None
        for attempt in range(2):
            try:
                user = accounts.get_session_user(token)
            except sqlite3.OperationalError:
                # A transient lock / I/O hiccup must not look like a logout;
                # retry once before giving up on the request.
                if attempt == 0:
                    time.sleep(0.05)
                    continue
                _print_redacted_exc()
                return None
            except Exception:
                _print_redacted_exc()
                return None
            if user is None:
                return None
            try:
                if accounts.renew_session(token):
                    # Re-issue the cookie so the browser-side Max-Age slides
                    # together with the database expiry.
                    self._set_session_cookie(token)
            except Exception:
                _print_redacted_exc()
            return user
        return None

    def _require_user(self, route: str) -> dict | None:
        user = self._current_user()
        if user is not None:
            return user
        if route.startswith("/api/"):
            self._send_json(
                401, {"ok": False, "error": "请先登录", "login_required": True}
            )
        else:
            try:
                needs_setup = accounts.count_users() == 0
            except Exception:
                _print_redacted_exc()
                needs_setup = False
            self._send_redirect("/setup" if needs_setup else "/login")
        return None

    def _send_redirect(self, location: str, status: int = 302) -> None:
        body = (
            "<!doctype html><html><head><meta charset=\"utf-8\">"
            f"<meta http-equiv=\"refresh\" content=\"0;url={location}\"></head>"
            f"<body><a href=\"{location}\">Redirecting…</a></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self._send_pending_cookies()
        self.end_headers()
        self.wfile.write(body)

    def _handle_auth_page(self, route: str) -> None:
        try:
            has_users = accounts.count_users() > 0
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "账号数据库不可用"})
            return
        user = self._current_user()
        is_setup = route in ("/setup", "/setup.html")
        is_login_register = route in (
            "/login",
            "/login.html",
            "/register",
            "/register.html",
        )
        if not has_users:
            if not is_setup:
                self._send_redirect("/setup")
                return
        else:
            if is_setup:
                self._send_redirect("/" if user else "/login")
                return
            if user and is_login_register:
                self._send_redirect("/")
                return
        self._dispatch_get()

    def _proxy_peer_trusted(self) -> bool:
        """Forwarding headers are only honored from configured proxy peers.

        Empty by default (trust no forwarded headers).  Set QWQ_TRUSTED_PROXIES
        to comma separated proxy IPs/CIDRs, e.g. 127.0.0.0/8,::1 when using
        cloudflared or a local reverse proxy.
        """
        try:
            peer = ipaddress.ip_address(str(self.client_address[0]).split("%")[0])
        except (ValueError, IndexError):
            return False
        raw = os.environ.get("QWQ_TRUSTED_PROXIES", "")
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                network = ipaddress.ip_network(item, strict=False)
            except ValueError:
                continue
            if peer.version == network.version and peer in network:
                return True
        return False

    def _client_ip(self) -> str:
        remote = str(self.client_address[0])
        if not self._proxy_peer_trusted():
            return remote
        cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            try:
                return str(ipaddress.ip_address(cf_ip))
            except ValueError:
                pass
        forwarded = self.headers.get("X-Forwarded-For") or ""
        # The right-most entry was appended by the trusted proxy we received
        # from; entries left of it are client-supplied and must not be trusted.
        for part in reversed(forwarded.split(",")):
            candidate = part.strip()
            if not candidate:
                continue
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
        return remote

    def _export_cors_origin(self, route: str) -> str | None:
        if route not in ("/api/run", "/api/run/stream"):
            return None
        # Local HTML exports may call these routes cross-origin only when the
        # operator explicitly opts in (Origin: null is broadly available to
        # sandboxed documents, even without authentication).
        if os.environ.get("QWQ_EXPORT_LOCAL_CORS") != "1":
            return None
        try:
            bound = ipaddress.ip_address(str(self.server.server_address[0]))
        except ValueError:
            return None
        if not bound.is_loopback:
            return None
        origin = (self.headers.get("Origin") or "").strip()
        if origin == "null":
            return "null"
        parsed = urlparse(origin)
        hostname = parsed.hostname or ""
        try:
            is_loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_loopback = hostname.lower() == "localhost"
        if parsed.scheme in ("http", "https") and is_loopback:
            return origin
        return None

    def _send_export_cors_headers(self, route: str) -> None:
        origin = self._export_cors_origin(route)
        if origin is None:
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")

    def _same_origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        origin_netloc = urlparse(origin).netloc.lower()
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").lower()
        if origin_netloc and origin_netloc == host:
            return True
        return self._export_cors_origin(urlparse(self.path).path) is not None

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._pending_cookies = []
        route = urlparse(self.path).path
        origin = self._export_cors_origin(route)
        if origin is None:
            self._send_json(403, {"ok": False, "error": "拒绝跨站请求"})
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self._send_security_headers()
        self.end_headers()

    def _login_rate_key(self, username: str) -> str:
        port = self.server.server_address[1]
        return f"{port}|{self._client_ip()}|{str(username).strip().lower()}"

    def _login_account_key(self, username: str) -> str:
        port = self.server.server_address[1]
        return f"{port}|account|{str(username).strip().lower()}"

    def _login_is_limited(
        self, key: str, limit: int = _LOGIN_MAX_FAILURES
    ) -> tuple[bool, int]:
        """Return (is_limited, seconds_until_unlock)."""
        now = time.time()
        with _LOGIN_LOCK:
            failures = [
                stamp
                for stamp in _LOGIN_FAILURES.get(key, [])
                if now - stamp < _LOGIN_WINDOW_SECONDS
            ]
            if failures:
                _LOGIN_FAILURES[key] = failures
            else:
                _LOGIN_FAILURES.pop(key, None)
            if len(failures) < limit:
                return False, 0
            retry_after = int(_LOGIN_WINDOW_SECONDS - (now - failures[0])) + 1
            return True, max(retry_after, 1)

    def _record_login_failure(self, key: str) -> None:
        now = time.time()
        with _LOGIN_LOCK:
            failures = [
                stamp
                for stamp in _LOGIN_FAILURES.get(key, [])
                if now - stamp < _LOGIN_WINDOW_SECONDS
            ]
            failures.append(now)
            _LOGIN_FAILURES[key] = failures
            if len(_LOGIN_FAILURES) > 4096:
                stale = [
                    stale_key
                    for stale_key, stamps in _LOGIN_FAILURES.items()
                    if not stamps or now - max(stamps) >= _LOGIN_WINDOW_SECONDS
                ]
                for stale_key in stale:
                    _LOGIN_FAILURES.pop(stale_key, None)

    def _clear_login_failures(self, key: str) -> None:
        with _LOGIN_LOCK:
            _LOGIN_FAILURES.pop(key, None)

    def do_GET(self) -> None:  # noqa: N802
        self._pending_cookies = []
        self.current_user = None
        route = urlparse(self.path).path
        if not self._auth_enabled():
            self.current_user = dict(_LOCAL_USER)
            self._dispatch_get()
            return
        if route in _ASSET_ROUTES or route == "/favicon.ico":
            self._dispatch_get()
            return
        if route in _AUTH_PAGES:
            self._handle_auth_page(route)
            return
        if route == "/api/auth/status":
            self._dispatch_get()
            return
        if route in _PAGE_ROUTES or route.startswith("/api/"):
            user = self._require_user(route)
            if user is None:
                return
            if (route in _ADMIN_PAGES or route.startswith("/api/admin/")) and user["role"] != "owner":
                if route.startswith("/api/"):
                    self._send_json(403, {"ok": False, "error": "仅管理员可访问"})
                else:
                    self._send_redirect("/")
                return
            self.current_user = user
            token = set_user_scope(user_data_dir(user["id"]), allow_env=False, user_id=user["id"])
            guard_token = net_guard.set_public_only(user["role"] != "owner")
            try:
                self._dispatch_get()
            finally:
                net_guard.reset_public_only(guard_token)
                reset_user_scope(token)
            return
        self._dispatch_get()

    def do_POST(self) -> None:  # noqa: N802
        self._pending_cookies = []
        self.current_user = None
        route = urlparse(self.path).path
        if not self._same_origin_ok():
            self._send_json(403, {"ok": False, "error": "拒绝跨站请求"})
            return
        if not self._auth_enabled():
            self.current_user = dict(_LOCAL_USER)
            self._dispatch_post()
            return
        if route in _PUBLIC_POST_ROUTES:
            self._dispatch_post()
            return
        if not route.startswith("/api/"):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        user = self._require_user(route)
        if user is None:
            return
        if route.startswith("/api/admin/") and user["role"] != "owner":
            self._send_json(403, {"ok": False, "error": "仅管理员可访问"})
            return
        self.current_user = user
        token = set_user_scope(user_data_dir(user["id"]), allow_env=False, user_id=user["id"])
        guard_token = net_guard.set_public_only(user["role"] != "owner")
        try:
            self._dispatch_post()
        finally:
            net_guard.reset_public_only(guard_token)
            reset_user_scope(token)

    def do_DELETE(self) -> None:  # noqa: N802
        self._pending_cookies = []
        self.current_user = None
        route = urlparse(self.path).path
        if not self._same_origin_ok():
            self._send_json(403, {"ok": False, "error": "拒绝跨站请求"})
            return
        if not self._auth_enabled():
            self.current_user = dict(_LOCAL_USER)
            self._dispatch_delete()
            return
        if not route.startswith("/api/"):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        user = self._require_user(route)
        if user is None:
            return
        if route.startswith("/api/admin/") and user["role"] != "owner":
            self._send_json(403, {"ok": False, "error": "仅管理员可访问"})
            return
        self.current_user = user
        token = set_user_scope(user_data_dir(user["id"]), allow_env=False, user_id=user["id"])
        guard_token = net_guard.set_public_only(user["role"] != "owner")
        try:
            self._dispatch_delete()
        finally:
            net_guard.reset_public_only(guard_token)
            reset_user_scope(token)

    def _dispatch_get(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        if route in _STATIC_ROUTES:
            self._send_static(STATIC_DIR / _STATIC_ROUTES[route])
            return
        if route == "/api/auth/status":
            self._handle_auth_status()
            return
        if route == "/api/mcp/servers":
            self._handle_mcp_servers()
            return
        if route == "/api/mcp/tools":
            self._handle_mcp_tools()
            return
        if route == "/api/health":
            cfg = public_llm_settings()
            payload = {
                "status": "ok",
                "mode": "llm" if cfg["api_key_configured"] else "offline-demo",
                "model": cfg.get("model"),
                "llm_configured": bool(cfg["api_key_configured"]),
            }
            self._send_json(200, payload)
            return
        if route == "/api/settings":
            self._send_json(
                200,
                {
                    "ok": True,
                    **public_llm_settings(),
                    "storage_dir": str(data_dir()),
                    "providers": list_providers(),
                },
            )
            return
        if route == "/api/credentials":
            self._handle_list_credentials()
            return
        if route.startswith("/api/admin/users/") and route.endswith("/credentials"):
            candidate = route[len("/api/admin/users/"):-len("/credentials")]
            if candidate.isdigit():
                self._handle_admin_list_credentials(int(candidate))
                return
        if route == "/api/admin/users":
            self._handle_admin_list_users()
            return
        if route == "/api/admin/invites":
            self._handle_admin_list_invites()
            return
        if route == "/api/workflows":
            self._send_json(
                200,
                {
                    "ok": True,
                    "workflows": list_saved_workflows(),
                    "storage_dir": str(data_dir()),
                },
            )
            return
        if route.startswith("/api/workflows/"):
            workflow_id = unquote(route[len("/api/workflows/"):])
            record = load_saved_workflow(workflow_id)
            if record is None:
                self._send_json(404, {"ok": False, "error": "workflow not found"})
                return
            self._send_json(
                200,
                {
                    "ok": True,
                    "id": record.get("id", workflow_id),
                    "workflow": record["workflow"],
                    "requirement": record.get("requirement", ""),
                    "saved_at": record.get("saved_at"),
                    "layout": record.get("layout", {}),
                },
            )
            return
        if route == "/favicon.ico":
            self._send_bytes(204, b"", "image/x-icon")
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def _dispatch_post(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        routes = (
            "/api/generate",
            "/api/generate/stream",
            "/api/run",
            "/api/run/stream",
            "/api/export/html",
            "/api/validate",
            "/api/settings",
            "/api/settings/test",
            "/api/workflows",
            "/api/auth/setup",
            "/api/auth/login",
            "/api/auth/register",
            "/api/auth/logout",
            "/api/admin/invites",
        )
        admin_user_id = None
        if route.startswith("/api/admin/users/"):
            candidate = route[len("/api/admin/users/"):]
            if candidate.isdigit():
                admin_user_id = int(candidate)
        if route not in routes and admin_user_id is None:
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        limit = (
            MAX_RUN_BODY_BYTES
            if route in ("/api/run", "/api/run/stream", "/api/export/html", "/api/validate", "/api/workflows")
            else MAX_BODY_BYTES
        )
        if length > limit:
            self._send_json(400, {"ok": False, "error": "invalid request body size"})
            return
        if length <= 0:
            if route == "/api/auth/logout":
                data = {}
            else:
                self._send_json(400, {"ok": False, "error": "invalid request body size"})
                return
        else:
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "request body must be JSON"})
                return

        if route == "/api/generate":
            self._handle_generate(data)
        elif route == "/api/generate/stream":
            self._handle_generate_stream(data)
        elif route == "/api/run":
            self._handle_run(data)
        elif route == "/api/run/stream":
            self._handle_run_stream(data)
        elif route == "/api/export/html":
            self._handle_export_html(data)
        elif route == "/api/validate":
            self._handle_validate(data)
        elif route == "/api/settings":
            self._handle_save_settings(data)
        elif route == "/api/settings/test":
            self._handle_test_settings(data)
        elif route == "/api/auth/setup":
            self._handle_auth_setup(data)
        elif route == "/api/auth/login":
            self._handle_auth_login(data)
        elif route == "/api/auth/register":
            self._handle_auth_register(data)
        elif route == "/api/auth/logout":
            self._handle_auth_logout(data)
        elif route == "/api/admin/invites":
            self._handle_admin_create_invite(data)
        elif admin_user_id is not None:
            self._handle_admin_update_user(admin_user_id, data)
        else:
            self._handle_save_workflow(data)

    def _dispatch_delete(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        if route.startswith("/api/admin/invites/"):
            code = unquote(route[len("/api/admin/invites/"):])
            if accounts.revoke_invite(code):
                self._send_json(200, {"ok": True, "revoked": code})
            else:
                self._send_json(404, {"ok": False, "error": "invite not found"})
            return
        if route.startswith("/api/credentials/"):
            credential_id = unquote(route[len("/api/credentials/"):])
            self._handle_delete_credential(credential_id)
            return
        if route.startswith("/api/workflows/"):
            workflow_id = unquote(route[len("/api/workflows/"):])
            if delete_saved_workflow(workflow_id):
                self._send_json(200, {"ok": True, "deleted": workflow_id})
            else:
                self._send_json(404, {"ok": False, "error": "workflow not found"})
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def _lan_ip(self) -> str:
        """Find a usable RFC1918 address, ignoring VPN/TUN benchmark ranges."""
        candidates: list[str] = []
        try:
            _, _, addresses = socket.gethostbyname_ex(socket.gethostname())
            candidates.extend(addresses)
        except OSError:
            pass
        for target in (
            ("192.168.1.1", 80),
            ("192.168.0.1", 80),
            ("192.168.2.1", 80),
            ("10.0.0.1", 80),
            ("172.16.0.1", 80),
            ("8.8.8.8", 80),
        ):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.connect(target)
                    candidates.append(sock.getsockname()[0])
            except OSError:
                continue
        private_networks = (
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
        )
        fallback = ""
        for ip in candidates:
            try:
                address = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if (
                address.version != 4
                or address.is_loopback
                or address.is_link_local
                or address.is_unspecified
            ):
                continue
            # 198.18.0.0/15 is used by benchmarking and some VPN/tunnel clients.
            if address in ipaddress.ip_network("198.18.0.0/15"):
                continue
            if any(address in network for network in private_networks):
                return ip
            if not fallback:
                fallback = ip
        return fallback

    def _invite_base_url(self) -> str:
        configured = os.environ.get("QWQ_PUBLIC_URL", "").strip().rstrip("/")
        if configured:
            return configured
        proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").strip()
        hostname = host.split(":")[0].strip("[]") if host else ""
        if host and hostname not in ("127.0.0.1", "localhost", "::1"):
            return f"{proto}://{host}"
        bound = str(self.server.server_address[0])
        port = self.server.server_address[1]
        if bound not in ("127.0.0.1", "::1", "localhost"):
            lan = self._lan_ip()
            if lan:
                return f"http://{lan}:{port}"
        if host:
            return f"{proto}://{host}"
        return f"http://127.0.0.1:{port}"

    def _invite_warning(self, base: str) -> str:
        host = urlparse(base).hostname or ""
        if host in ("127.0.0.1", "localhost", "::1"):
            return (
                "当前邀请链接指向本机回环地址，手机无法访问。请用 --host 0.0.0.0 启动服务"
                "（同一 Wi-Fi），或设置 QWQ_PUBLIC_URL 为公网/隧道地址后重启。"
            )
        try:
            if ipaddress.ip_address(host).is_private:
                return (
                    "当前邀请链接使用局域网地址；手机需与这台电脑在同一 Wi-Fi。"
                    "跨网络分享请使用公网隧道/域名，并把 QWQ_PUBLIC_URL 设为该地址。"
                )
        except ValueError:
            pass
        return ""

    # -- auth / admin handlers -------------------------------------------

    def _user_with_usage(self, user: dict) -> dict:
        data = dict(user)
        try:
            data["usage_today"] = accounts.usage_today(user["id"])
        except Exception:
            data["usage_today"] = {"generations": 0, "runs": 0}
        return data

    def _handle_auth_status(self) -> None:
        if not self._auth_enabled():
            self._send_json(
                200,
                {
                    "ok": True,
                    "auth_enabled": False,
                    "needs_setup": False,
                    "authenticated": True,
                    "user": dict(_LOCAL_USER),
                },
            )
            return
        try:
            needs_setup = accounts.count_users() == 0
            user = self._current_user()
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "账号数据库不可用"})
            return
        payload = {
            "ok": True,
            "auth_enabled": True,
            "needs_setup": needs_setup,
            "authenticated": bool(user),
            "user": self._user_with_usage(user) if user else None,
        }
        self._send_json(200, payload)

    def _handle_auth_setup(self, data) -> None:
        if not self._auth_enabled():
            self._send_json(400, {"ok": False, "error": "当前是本地单用户模式"})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        try:
            credentials.load_master_key()
        except credentials.CredentialError as exc:
            self._send_json(503, {"ok": False, "error": str(exc)})
            return
        try:
            user = accounts.setup_owner(data.get("username", ""), data.get("password", ""))
        except accounts.AccountError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "创建管理员失败"})
            return
        imported = False
        try:
            imported = migrate_legacy_data(user["id"])
        except Exception:
            _print_redacted_exc()
        try:
            credentials.migrate_user_plaintext_settings(user["id"])
            credentials.migrate_root_plaintext_settings(user["id"])
        except Exception:
            _print_redacted_exc()
            self._send_json(
                500,
                {"ok": False, "error": "加密迁移失败，请检查服务器主密钥配置后重试"},
            )
            return
        token = accounts.create_session(user["id"])
        self._set_session_cookie(token)
        self._send_json(
            200,
            {
                "ok": True,
                "user": self._user_with_usage(user),
                "imported_legacy_data": imported,
            },
        )

    def _handle_auth_login(self, data) -> None:
        if not self._auth_enabled():
            self._send_json(400, {"ok": False, "error": "当前是本地单用户模式"})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        username = data.get("username", "")
        password = data.get("password", "")
        rate_key = self._login_rate_key(username)
        account_key = self._login_account_key(username)
        limited, retry_after = self._login_is_limited(rate_key)
        if not limited:
            limited, retry_after = self._login_is_limited(
                account_key, _LOGIN_MAX_ACCOUNT_FAILURES
            )
        if limited:
            minutes = max(1, (retry_after + 59) // 60)
            self._send_json(
                429,
                {
                    "ok": False,
                    "error": f"登录尝试次数过多，请约 {minutes} 分钟后再试（或联系管理员解锁）",
                    "retry_after_seconds": retry_after,
                },
            )
            return
        user = accounts.authenticate(username, password)
        if user is None:
            self._record_login_failure(rate_key)
            self._record_login_failure(account_key)
            self._send_json(401, {"ok": False, "error": "用户名或密码错误"})
            return
        self._clear_login_failures(rate_key)
        self._clear_login_failures(account_key)
        old_token = self._session_token()
        if old_token:
            accounts.delete_session(old_token)
        token = accounts.create_session(user["id"])
        self._set_session_cookie(token)
        self._send_json(200, {"ok": True, "user": self._user_with_usage(user)})

    def _handle_auth_register(self, data) -> None:
        if not self._auth_enabled():
            self._send_json(400, {"ok": False, "error": "当前是本地单用户模式"})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        invite = data.get("invite") or data.get("code") or ""
        try:
            user = accounts.register_with_invite(
                invite, data.get("username", ""), data.get("password", "")
            )
        except accounts.AccountError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "注册失败"})
            return
        token = accounts.create_session(user["id"])
        self._set_session_cookie(token)
        self._send_json(200, {"ok": True, "user": self._user_with_usage(user)})

    def _handle_auth_logout(self, data) -> None:
        token = self._session_token()
        if token:
            try:
                accounts.delete_session(token)
            except Exception:
                _print_redacted_exc()
        self._clear_session_cookie()
        self._send_json(200, {"ok": True})

    def _handle_admin_list_users(self) -> None:
        try:
            users = accounts.list_users_with_usage()
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "读取用户失败"})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "users": users,
                "me": self.current_user["id"] if self.current_user else None,
            },
        )

    def _handle_admin_update_user(self, user_id: int, data) -> None:
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        unlocked = 0
        if data.get("unlock_login"):
            target = accounts.get_user_by_id(user_id)
            if target is None:
                self._send_json(404, {"ok": False, "error": "用户不存在"})
                return
            unlocked = clear_login_failures_for_username(target["username"])
            if not any(
                key in data
                for key in ("daily_generations", "daily_runs", "max_workflows", "is_active")
            ):
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "user": self._user_with_usage(target),
                        "unlocked": unlocked,
                    },
                )
                return
        try:
            user = accounts.update_user(
                user_id,
                daily_generations=data.get("daily_generations"),
                daily_runs=data.get("daily_runs"),
                max_workflows=data.get("max_workflows"),
                is_active=data.get("is_active") if "is_active" in data else None,
            )
        except accounts.AccountError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "更新用户失败"})
            return
        payload = {"ok": True, "user": self._user_with_usage(user)}
        if unlocked:
            payload["unlocked"] = unlocked
        self._send_json(200, payload)

    def _handle_admin_list_invites(self) -> None:
        try:
            invites = accounts.list_invites()
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "读取邀请失败"})
            return
        base = self._invite_base_url()
        self._send_json(
            200,
            {
                "ok": True,
                "invites": invites,
                "invite_base_url": base,
                "invite_warning": self._invite_warning(base),
            },
        )

    def _handle_admin_create_invite(self, data) -> None:
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        try:
            invite = accounts.create_invite(
                self.current_user["id"],
                max_uses=data.get("max_uses", 1),
                expires_days=data.get("expires_days", 7),
                daily_generations=data.get("daily_generations"),
                daily_runs=data.get("daily_runs"),
                max_workflows=data.get("max_workflows"),
                note=data.get("note", ""),
            )
        except accounts.AccountError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "创建邀请失败"})
            return
        invite["url_path"] = "/register?invite=" + invite["code"]
        self._send_json(200, {"ok": True, "invite": invite})

    def _handle_list_credentials(self) -> None:
        """Return only safe metadata for the current user's credentials."""
        try:
            items = credentials.list_credentials(self.current_user["id"])
            active = str((load_saved_settings() or {}).get("credential_id") or "")
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "读取凭据失败"})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "credentials": items,
                "active_credential_id": active or None,
            },
        )

    def _handle_admin_list_credentials(self, user_id: int) -> None:
        target = accounts.get_user_by_id(user_id)
        if target is None:
            self._send_json(404, {"ok": False, "error": "用户不存在"})
            return
        try:
            items = credentials.list_credentials(user_id)
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "读取凭据失败"})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "user": {
                    "id": target["id"],
                    "username": target["username"],
                },
                "credentials": items,
            },
        )

    def _handle_delete_credential(self, credential_id: str) -> None:
        user_id = self.current_user["id"]
        if not credentials.delete_credential(user_id, credential_id):
            self._send_json(404, {"ok": False, "error": "凭据不存在"})
            return
        saved = load_saved_settings()
        if str(saved.get("credential_id") or "") == credential_id:
            saved.pop("credential_id", None)
            save_saved_settings(saved)
        self._send_json(200, {"ok": True, "deleted": credential_id})

    # -- quota helpers ----------------------------------------------------

    def _member_llm_base_url_error(self) -> str | None:
        """Return a reason when a member's configured model endpoint is unsafe.

        Members may only call public HTTPS model endpoints.  Owners and the
        local single-user mode keep access to localhost/LAN model servers.
        """
        if not net_guard.public_only():
            return None
        try:
            settings = public_llm_settings()
        except Exception:
            return None
        if not settings.get("api_key_configured"):
            return None
        base_url = str(settings.get("base_url") or "")
        try:
            net_guard.validate_public_url(base_url, https_only=True)
        except net_guard.URLSafetyError as exc:
            return str(exc)
        return None

    def _reject_unsafe_llm_base_url(self) -> bool:
        problem = self._member_llm_base_url_error()
        if problem is None:
            return False
        self._send_json(
            400,
            {
                "ok": False,
                "error": "当前账号的模型地址不被允许（成员账号仅支持公网 HTTPS）：" + problem,
            },
        )
        return True

    def _consume_quota(self, kind: str) -> bool:
        if not self._auth_enabled() or not self.current_user or not self.current_user.get("id"):
            return True
        try:
            allowed, message = accounts.consume_usage(self.current_user["id"], kind)
        except Exception:
            _print_redacted_exc()
            self._send_json(500, {"ok": False, "error": "配额检查失败"})
            return False
        if not allowed:
            self._send_json(429, {"ok": False, "error": message, "quota_exceeded": True})
            return False
        return True

    def _within_workflow_quota(self, workflow: dict) -> bool:
        if not self._auth_enabled() or not self.current_user or not self.current_user.get("id"):
            return True
        workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            return True
        try:
            safe_id = workflow_safe_id(workflow_id)
            if load_saved_workflow(safe_id) is not None:
                return True
            quota = int((self.current_user.get("quota") or {}).get("max_workflows", 0))
            count = len(list_saved_workflows())
        except Exception:
            _print_redacted_exc()
            return True
        if count >= quota:
            self._send_json(
                429,
                {
                    "ok": False,
                    "error": f"保存工作流数量已达配额（{count}/{quota}）",
                    "quota_exceeded": True,
                },
            )
            return False
        return True

    def _handle_save_settings(self, data) -> None:
        with saved_settings_lock():
            self._handle_save_settings_locked(data)

    def _handle_save_settings_locked(self, data) -> None:
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        auth_scoped = bool(
            self._auth_enabled()
            and self.current_user
            and self.current_user.get("id")
        )
        existing = load_saved_settings()
        errors: list[str] = []
        clear_api_key = data.get("clear_api_key") is True
        new_api_key = ""

        if "api_key" in data:
            key = data.get("api_key")
            if key is not None and not isinstance(key, str):
                errors.append("api_key must be a string")
            elif isinstance(key, str) and key.strip():
                new_api_key = key.strip()

        if "base_url" in data:
            value = data.get("base_url")
            if not isinstance(value, str):
                errors.append("base_url must be a string")
            else:
                normalized = normalize_base_url(value)
                parsed = urlparse(normalized)
                if parsed.scheme not in ("http", "https") or not parsed.netloc:
                    errors.append("base_url must be an http(s) URL")
                else:
                    if net_guard.public_only():
                        try:
                            # Syntax-only here: full DNS resolution happens on
                            # test and on every model call, so saving settings
                            # never depends on outside network availability.
                            net_guard.validate_public_url(
                                normalized, https_only=True, resolve=False
                            )
                        except net_guard.URLSafetyError as exc:
                            errors.append(
                                "成员账号的 base_url 必须是可公开访问的 HTTPS 地址：" + str(exc)
                            )
                        else:
                            existing["base_url"] = normalized
                    else:
                        existing["base_url"] = normalized
        if "model" in data:
            value = data.get("model")
            if not isinstance(value, str) or not value.strip():
                errors.append("model must be a non-empty string")
            elif any(ch.isspace() for ch in value.strip()):
                errors.append("model 不能包含空格，请选择模型列表中的 ID 或填写 API 文档中的模型 ID")
            else:
                existing["model"] = value.strip()

        numeric_fields = {
            "timeout": ("timeout", 1.0, 3600.0),
            "read_timeout": ("read_timeout", 1.0, 600.0),
        }
        for field, (key, low, high) in numeric_fields.items():
            if field not in data:
                continue
            try:
                number = float(data.get(field))
            except (TypeError, ValueError):
                errors.append(f"{field} must be a number")
                continue
            if not (low <= number <= high):
                errors.append(f"{field} must be between {low:g} and {high:g}")
            else:
                existing[key] = number

        if "max_tokens" in data:
            value = data.get("max_tokens")
            try:
                number = int(value)
            except (TypeError, ValueError):
                errors.append("max_tokens must be an integer")
            else:
                if not (1 <= number <= 2_000_000):
                    errors.append("max_tokens must be between 1 and 2000000")
                else:
                    existing["max_tokens"] = number

        if "temperature" in data:
            value = data.get("temperature")
            if value is None or value == "":
                existing.pop("temperature", None)
            else:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    errors.append("temperature must be a number or empty")
                else:
                    if not (0.0 <= number <= 2.0):
                        errors.append("temperature must be between 0 and 2")
                    else:
                        existing["temperature"] = number

        if errors:
            self._send_json(400, {"ok": False, "error": "; ".join(errors)})
            return

        if auth_scoped:
            user_id = int(self.current_user["id"])
            existing.pop("api_key", None)
            provider = provider_for_base_url(str(existing.get("base_url") or "")) or "custom"
            active_id = str(existing.get("credential_id") or "").strip()
            try:
                if clear_api_key and active_id:
                    credentials.delete_credential(user_id, active_id)
                    active_id = ""
                    existing.pop("credential_id", None)
                if new_api_key:
                    if active_id and credentials.get_credential_metadata(user_id, active_id):
                        credentials.update_credential(
                            user_id,
                            active_id,
                            api_key=new_api_key,
                            provider=provider,
                        )
                    else:
                        meta = credentials.create_credential(
                            user_id,
                            new_api_key,
                            name=("默认 API Key" if provider == "custom" else provider + " API Key"),
                            provider=provider,
                        )
                        active_id = meta["id"]
                        existing["credential_id"] = active_id
                elif active_id:
                    if credentials.get_credential_metadata(user_id, active_id):
                        # Empty api_key means the user edited other fields only;
                        # keep the existing ciphertext/iv/auth tag untouched.
                        credentials.update_credential(
                            user_id, active_id, provider=provider
                        )
                    else:
                        existing.pop("credential_id", None)
            except credentials.CredentialError as exc:
                self._send_json(503, {"ok": False, "error": str(exc)})
                return
            save_saved_settings(existing)
        else:
            # Local single-user mode only: preserve the legacy plaintext
            # settings flow so QWQ_AUTH_DISABLED=1 development remains easy.
            if clear_api_key:
                existing.pop("api_key", None)
            if new_api_key:
                existing["api_key"] = new_api_key
            save_saved_settings(existing)

        self._send_json(
            200,
            {
                "ok": True,
                "message": "设置已保存",
                **public_llm_settings(),
                "storage_dir": str(data_dir()),
                "providers": list_providers(),
            },
        )

    def _handle_test_settings(self, data) -> None:
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        current = public_llm_settings()
        try:
            current_key = (llm_env_settings() or {}).get("api_key", "")
        except credentials.CredentialError as exc:
            self._send_json(503, {"ok": False, "error": str(exc)})
            return
        except LLMRequestError:
            # A member's stored base_url is unsafe; the effective URL is
            # validated explicitly below before probing.
            current_key = ""
        api_key = current_key
        if isinstance(data.get("api_key"), str) and data["api_key"].strip():
            api_key = data["api_key"].strip()
        base_url = data.get("base_url") if isinstance(data.get("base_url"), str) and data["base_url"].strip() else current.get("base_url", "")
        base_url = normalize_base_url(base_url)
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            self._send_json(400, {"ok": False, "error": "base_url must be an http(s) URL"})
            return
        if not api_key:
            self._send_json(400, {"ok": False, "error": "请先填写 API Key"})
            return
        if net_guard.public_only():
            try:
                net_guard.validate_public_url(base_url, https_only=True)
            except net_guard.URLSafetyError as exc:
                self._send_json(
                    400,
                    {
                        "ok": False,
                        "error": "成员账号的模型地址必须是可公开访问的 HTTPS 地址：" + str(exc),
                    },
                )
                return
        try:
            timeout = float(data.get("timeout") or current.get("timeout") or 20.0)
        except (TypeError, ValueError):
            timeout = 20.0
        model = current.get("model", "")
        if isinstance(data.get("model"), str) and data["model"].strip():
            model = data["model"].strip()
        result = probe_api_connection(
            api_key=api_key,
            base_url=base_url,
            timeout=min(timeout, 20.0),
            model=model,
        )
        if result["ok"]:
            self._send_json(
                200,
                {
                    "ok": True,
                    "message": result["message"],
                    "models": result["models"],
                },
            )
        else:
            self._send_json(502, {"ok": False, "error": result["message"]})

    def _handle_mcp_servers(self) -> None:
        allowed = mcp_client.mcp_access_allowed(self.current_user)
        servers = []
        for item in mcp_client.mcp_server_public_info():
            cmd_available = item.pop("command_available", False)
            servers.append(
                {
                    "name": item["name"],
                    "description": item["description"],
                    "available": bool(allowed and cmd_available),
                }
            )
        self._send_json(200, {"ok": True, "mcp_enabled": allowed, "servers": servers})

    def _handle_mcp_tools(self) -> None:
        if not mcp_client.mcp_access_allowed(self.current_user):
            self._send_json(403, {"ok": False, "error": mcp_client.MCP_MEMBER_FORBIDDEN_MESSAGE})
            return
        qs = parse_qs(urlparse(self.path).query)
        server_name = (qs.get("server") or [""])[0].strip()
        if not server_name or server_name not in mcp_client.MCP_SERVERS:
            available = "、".join(mcp_client.MCP_SERVERS.keys())
            self._send_json(400, {"ok": False, "error": f"未知的 MCP 服务名 {server_name!r}。可用服务：{available}"})
            return
        try:
            raw_tools = mcp_client.list_mcp_tools(server_name)
        except mcp_client.McpError as exc:
            msg = f"MCP 服务连接失败（{exc.code}），请检查该服务命令是否可启动、是否超时"
            self._send_json(502, {"ok": False, "error": redact_text(msg)})
            return
        except Exception:
            self._send_json(502, {"ok": False, "error": "获取 MCP 工具列表失败，请检查服务运行环境"})
            return
        tools = [
            {
                "name": str(t.get("name", "")),
                "description": str(t.get("description") or ""),
                "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {},
            }
            for t in raw_tools
            if isinstance(t, dict) and t.get("name")
        ]
        self._send_json(200, {"ok": True, "server": server_name, "tools": tools})

    def _handle_export_html(self, data) -> None:
        if not isinstance(data, dict) or not isinstance(data.get("workflow"), dict):
            self._send_json(400, {"ok": False, "error": "workflow object is required"})
            return
        workflow = data["workflow"]
        validation = validate_runtime_workflow(workflow)
        if not validation.is_valid:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "工作流未通过导出前校验，请先修复标注的问题",
                    "validation": {
                        "is_valid": False,
                        "errors": [
                            {"code": issue.code, "path": issue.path, "message": issue.message}
                            for issue in validation.errors
                        ],
                    },
                },
            )
            return
        try:
            page = build_export_html(workflow)
        except OSError:
            self._send_json(500, {"ok": False, "error": "生成 HTML 失败，请检查安装文件是否完整"})
            return
        self._send_json(
            200,
            {"ok": True, "filename": export_filename(workflow), "html": page},
        )

    def _handle_validate(self, data) -> None:
        if not isinstance(data, dict) or not isinstance(data.get("workflow"), dict):
            self._send_json(400, {"ok": False, "error": "workflow object is required"})
            return
        validation = validate_runtime_workflow(data["workflow"])
        self._send_json(
            200,
            {
                "ok": True,
                "validation": {
                    "is_valid": validation.is_valid,
                    "errors": [
                        {
                            "code": issue.code,
                            "path": issue.path,
                            "message": issue.message,
                        }
                        for issue in validation.errors
                    ],
                },
            },
        )

    def _handle_save_workflow(self, data) -> None:
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "request body must be a JSON object"})
            return
        workflow = data.get("workflow")
        requirement = data.get("requirement", "")
        layout = data.get("layout", {})
        if not isinstance(workflow, dict):
            self._send_json(400, {"ok": False, "error": "workflow object is required"})
            return
        if not isinstance(requirement, str):
            requirement = ""
        if not isinstance(layout, dict):
            layout = {}
        if not self._within_workflow_quota(workflow):
            return
        try:
            metadata = save_workflow(workflow, requirement, layout=layout)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": f"could not save workflow: {exc}"})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "workflow": metadata,
                "storage_dir": str(data_dir()),
            },
        )

    def _validated_requirement(self, data) -> str | None:
        requirement = data.get("requirement") if isinstance(data, dict) else None
        if not isinstance(requirement, str) or not requirement.strip():
            self._send_json(400, {"ok": False, "error": "requirement is required"})
            return None
        if len(requirement) > MAX_REQUIREMENT_CHARS:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": f"requirement is longer than {MAX_REQUIREMENT_CHARS} characters",
                },
            )
            return None
        return requirement.strip()

    def _handle_generate(self, data) -> None:
        requirement = self._validated_requirement(data)
        if requirement is None:
            return
        if self._reject_unsafe_llm_base_url():
            return
        if not self._consume_quota("generations"):
            return

        started = time.perf_counter()
        with usage_context() as tracker:
            try:
                result = generate_and_validate(requirement, agent_from_env())
            except LLMRequestError as exc:
                self._send_json(
                    502,
                    {"ok": False, "error": str(exc), "ai_usage": tracker.summary()},
                )
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                _print_redacted_exc()
                self._send_json(
                    500,
                    {"ok": False, "error": f"server error: {exc}", "ai_usage": tracker.summary()},
                )
                return

            duration_ms = (time.perf_counter() - started) * 1000.0
            payload = _public_payload(requirement, result, duration_ms)
            payload["ai_usage"] = tracker.summary()
            self._send_json(200, payload)

    # -- Server-Sent Events ------------------------------------------------

    def _sse_write(self, event: str, data: dict) -> None:
        payload = redact_text(json.dumps(data, ensure_ascii=False))
        frame = (
            f"event: {event}\n".encode("utf-8")
            + b"data: "
            + payload.encode("utf-8")
            + b"\n\n"
        )
        self.wfile.write(frame)
        self.wfile.flush()

    def _sse_write_safe(self, event: str, data: dict) -> None:
        try:
            self._sse_write(event, data)
        except (BrokenPipeError, ConnectionResetError, ValueError):
            pass

    def _handle_generate_stream(self, data) -> None:
        requirement = self._validated_requirement(data)
        if requirement is None:
            return
        if self._reject_unsafe_llm_base_url():
            return
        if not self._consume_quota("generations"):
            return

        self.close_connection = True  # SSE has no Content-Length; close to end.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()

        started = time.perf_counter()
        with usage_context() as tracker:
            try:
                for event in generate_and_validate_stream(requirement, agent_from_env()):
                    if event["type"] == "result":
                        duration_ms = (time.perf_counter() - started) * 1000.0
                        payload = _public_payload(requirement, event["result"], duration_ms)
                        payload["ai_usage"] = tracker.summary()
                        self._sse_write("result", payload)
                    else:
                        data_fields = {k: v for k, v in event.items() if k != "type"}
                        self._sse_write(event["type"], data_fields)
            except LLMRequestError as exc:
                self._sse_write_safe(
                    "error",
                    {"ok": False, "error": str(exc), "ai_usage": tracker.summary()},
                )
            except (BrokenPipeError, ConnectionResetError, ValueError):
                # Client disconnected mid-stream; nothing more to do.
                pass
            except Exception as exc:  # pragma: no cover - defensive boundary
                _print_redacted_exc()
                self._sse_write_safe(
                    "error",
                    {"ok": False, "error": f"server error: {exc}", "ai_usage": tracker.summary()},
                )

    def _validated_run_input(self, data) -> tuple[dict, dict] | None:
        workflow = data.get("workflow") if isinstance(data, dict) else None
        inputs = data.get("inputs", {}) if isinstance(data, dict) else None
        if not isinstance(workflow, dict):
            self._send_json(400, {"ok": False, "error": "workflow object is required"})
            return None
        if inputs is None:
            inputs = {}
        if not isinstance(inputs, dict):
            self._send_json(400, {"ok": False, "error": "inputs must be an object"})
            return None

        validation = validate_runtime_workflow(workflow)
        if not validation.is_valid:
            self._send_json(
                400,
                {
                    "ok": False,
                    "error": "工作流未通过运行前校验（存在结构或节点参数问题，已阻止运行）",
                    "validation": {
                        "is_valid": False,
                        "errors": [
                            {"code": issue.code, "path": issue.path, "message": issue.message}
                            for issue in validation.errors
                        ],
                    },
                },
            )
            return None
        if not mcp_client.mcp_access_allowed(self.current_user):
            has_mcp_node = any(
                isinstance(n, dict)
                and n.get("type") == "tool"
                and isinstance(n.get("config"), dict)
                and n["config"].get("tool_name") == "mcp"
                for n in (workflow.get("nodes") or [])
            )
            if has_mcp_node:
                self._send_json(
                    403,
                    {"ok": False, "error": mcp_client.MCP_MEMBER_FORBIDDEN_MESSAGE, "code": "MCP_FORBIDDEN"},
                )
                return None
        return workflow, inputs

    @staticmethod
    def _run_payload(execution_mode: str, context: dict, context_validation, duration_ms: float) -> dict:
        return {
            "ok": True,
            "execution_mode": execution_mode,
            "context": context,
            "context_validation": {
                "is_valid": context_validation.is_valid,
                "errors": [
                    {"code": issue.code, "path": issue.path, "message": issue.message}
                    for issue in context_validation.errors
                ],
            },
            "duration_ms": round(duration_ms, 1),
        }

    def _handle_run(self, data) -> None:
        run_input = self._validated_run_input(data)
        if run_input is None:
            return
        if self._reject_unsafe_llm_base_url():
            return
        if not self._consume_quota("runs"):
            return
        workflow, inputs = run_input

        try:
            llm_fn = llm_callable_from_env()
        except credentials.CredentialError as exc:
            self._send_json(503, {"ok": False, "error": str(exc)})
            return
        except LLMRequestError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        execution_mode = "llm" if llm_fn is not None else "offline-demo"
        if llm_fn is None:
            llm_fn = offline_chat_completion

        started = time.perf_counter()
        with usage_context() as tracker:
            try:
                context = execute_workflow(
                    workflow,
                    inputs,
                    llm_fn=llm_fn,
                    allow_mcp=mcp_client.mcp_access_allowed(self.current_user),
                    validate_ir=False,
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                _print_redacted_exc()
                self._send_json(
                    500,
                    {"ok": False, "error": f"server error: {exc}", "ai_usage": tracker.summary()},
                )
                return

            duration_ms = (time.perf_counter() - started) * 1000.0
            context_validation = validate_execution_context(context, workflow)
            payload = self._run_payload(
                execution_mode, context, context_validation, duration_ms
            )
            payload["ai_usage"] = tracker.summary()
            self._send_json(200, payload)

    def _handle_run_stream(self, data) -> None:
        run_input = self._validated_run_input(data)
        if run_input is None:
            return
        if self._reject_unsafe_llm_base_url():
            return
        if not self._consume_quota("runs"):
            return
        workflow, inputs = run_input

        self.close_connection = True  # SSE has no Content-Length; close to end.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self._send_export_cors_headers("/api/run/stream")
        self.end_headers()
        self.wfile.flush()

        try:
            llm_fn = llm_callable_from_env()
            llm_stream_fn = llm_stream_callable_from_env()
            llm_events_fn = llm_stream_events_callable_from_env()
        except credentials.CredentialError as exc:
            self._sse_write_safe("error", {"ok": False, "error": str(exc)})
            return
        except LLMRequestError as exc:
            self._sse_write_safe("error", {"ok": False, "error": str(exc)})
            return
        execution_mode = "llm" if llm_fn is not None else "offline-demo"
        if llm_fn is None:
            llm_fn = offline_chat_completion

        started = time.perf_counter()
        with usage_context() as tracker:
            try:
                context = execute_workflow(
                    workflow,
                    inputs,
                    llm_fn=llm_fn,
                    llm_stream_fn=llm_stream_fn,
                    llm_events_fn=llm_events_fn,
                    allow_mcp=mcp_client.mcp_access_allowed(self.current_user),
                    validate_ir=False,
                    on_event=lambda event: self._sse_write(
                        event["type"], {k: v for k, v in event.items() if k != "type"}
                    ),
                )
                duration_ms = (time.perf_counter() - started) * 1000.0
                context_validation = validate_execution_context(context, workflow)
                payload = self._run_payload(
                    execution_mode, context, context_validation, duration_ms
                )
                payload["ai_usage"] = tracker.summary()
                self._sse_write("result", payload)
            except (BrokenPipeError, ConnectionResetError):
                # Client disconnected mid-run; the executor has already aborted.
                pass
            except Exception as exc:  # pragma: no cover - defensive boundary
                _print_redacted_exc()
                self._sse_write_safe(
                    "error",
                    {"ok": False, "error": f"server error: {exc}", "ai_usage": tracker.summary()},
                )


def _print_cli(requirement: str, result: PipelineResult) -> int:
    payload = result.to_payload()
    print(f"mode: {payload['mode']}  attempts: {payload['attempts']}")
    if result.workflow is not None:
        print(json.dumps(result.workflow, ensure_ascii=False, indent=2))
    if result.is_valid:
        print("\nVALIDATION: PASS (0 errors)")
        return 0
    print("\nVALIDATION: FAIL")
    for issue in result.errors:
        print(f"  - {issue.path or '/'} [{issue.code}] {issue.message}")
    if result.error:
        print(f"error: {result.error}")
    return 1


def validate_bind_security(host: str) -> str | None:
    """Refuse to expose unauthenticated mode beyond the local loopback interface."""
    if os.environ.get("QWQ_AUTH_DISABLED", "") != "1":
        return None
    value = str(host or "").strip().lower()
    if value == "localhost":
        return None
    try:
        if ipaddress.ip_address(value).is_loopback:
            return None
    except ValueError:
        pass
    return (
        "安全拒绝：QWQ_AUTH_DISABLED=1（免登录模式）只能绑定 127.0.0.1、::1 或 localhost；"
        f"当前绑定地址为 {host!r}。如需局域网访问，请移除 QWQ_AUTH_DISABLED=1，保留多用户登录与邀请制。"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Minimal QwQ Workflow IR app")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cli", metavar="REQUIREMENT", help="run one requirement in the terminal")
    parser.add_argument(
        "--public-url",
        help="public base URL used in invite links (e.g. a tunnel or LAN address)",
    )
    args = parser.parse_args(argv)
    if args.public_url:
        os.environ["QWQ_PUBLIC_URL"] = args.public_url.strip().rstrip("/")

    if args.cli is not None:
        try:
            result = generate_and_validate(args.cli, agent_from_env())
        except LLMRequestError as exc:
            print(f"LLM request failed: {exc}", file=sys.stderr)
            return 2
        return _print_cli(args.cli, result)

    bind_error = validate_bind_security(args.host)
    if bind_error:
        print(bind_error, file=sys.stderr)
        return 2

    server = QwQHTTPServer((args.host, args.port), QwQHandler)
    if os.environ.get("QWQ_AUTH_DISABLED", "") == "1":
        agent = agent_from_env()
        mode = (
            "LLM: " + getattr(agent, "model", "?")
            if agent.mode == "llm"
            else "offline demo (no API key)"
        )
        print(f"mode: {mode}  (auth disabled: local single-user)")
    else:
        accounts.init_db()
        try:
            credentials.load_master_key()
            credentials.init_db()
            users = accounts.list_users_with_usage()
            for item in users:
                credentials.migrate_user_plaintext_settings(item["id"])
            owner = next((item for item in users if item.get("role") == "owner"), None)
            if owner is not None:
                credentials.migrate_root_plaintext_settings(owner["id"])
        except Exception as exc:
            if isinstance(exc, credentials.CredentialError):
                print(f"error: {exc}", file=sys.stderr)
            else:
                _print_redacted_exc()
            return 2
        mode = "multi-user (login required, invite-only registration)"
        print(f"mode: {mode}")
        try:
            if accounts.count_users() == 0:
                print("first run: open /setup to create the owner account")
        except Exception:
            _print_redacted_exc()
    print(f"QwQ minimal app: http://{args.host}:{args.port}")
    print("press Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
