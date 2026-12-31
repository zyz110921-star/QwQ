#!/usr/bin/env python3
"""Offline self-check with runtime-generated temporary data (never touches ~/.qwq)."""

from __future__ import annotations

import http.cookiejar
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="qwq-smoke-data-") as data_dir:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ)
        for key in list(env):
            if key in (
                "QWQ_AUTH_DISABLED", "APP_MASTER_KEY", "QWQ_LLM_API_KEY", "MOONSHOT_API_KEY",
                "MOONSHOTAI_CN_API_KEY", "http_proxy", "https_proxy", "all_proxy",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            ):
                env.pop(key, None)
        env.update(QWQ_DATA_DIR=data_dir, no_proxy="*", NO_PROXY="*", PYTHONDONTWRITEBYTECODE="1")
        log_path = Path(data_dir) / "server.log"
        with log_path.open("w") as log:
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "src/web/server.py"), "--host", "127.0.0.1", "--port", str(port)],
                cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
            )
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        base = f"http://127.0.0.1:{port}"

        def request(method: str, path: str, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            req = urllib.request.Request(
                base + path, data=data, headers={"Content-Type": "application/json"}, method=method
            )
            try:
                with opener.open(req, timeout=20) as response:
                    raw = response.read()
                    return response.status, json.loads(raw) if raw and "json" in response.headers.get("Content-Type", "") else raw
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read() or b"{}")

        try:
            ready = False
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("服务进程提前退出")
                try:
                    status, _ = request("GET", "/api/auth/status")
                    if status == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.1)
            if not ready:
                raise RuntimeError("服务未就绪")

            status, unauth = request("GET", "/api/settings")
            if status != 401:
                raise RuntimeError(f"未登录接口应返回 401，实际 {status}")

            password = secrets.token_urlsafe(18) + "aA1!"
            status, _ = request("POST", "/api/auth/setup", {"username": "smoke_owner", "password": password})
            if status != 200:
                raise RuntimeError(f"初始化失败：{status}")

            key_value = "smoke-test-key-" + secrets.token_hex(24)
            status, saved = request(
                "POST", "/api/settings",
                {"api_key": key_value, "base_url": "https://api.example.com/v1", "model": "smoke-model"},
            )
            if status != 200 or key_value in json.dumps(saved, ensure_ascii=False):
                raise RuntimeError("设置保存失败或响应泄露 Key")

            user_settings = Path(data_dir) / "users" / "1" / "settings.json"
            db_file = Path(data_dir) / "qwq.db"
            master_key = Path(data_dir) / "app_master_key"
            if key_value in user_settings.read_text(encoding="utf-8") or key_value.encode() in db_file.read_bytes():
                raise RuntimeError("凭据明文落盘检查失败")
            if stat.S_IMODE(master_key.stat().st_mode) != 0o600:
                raise RuntimeError("主密钥权限不是 0600")

            workflow = {
                "id": "wf_smoke_deterministic", "name": "离线确定性自检工作流", "version": "0.2.0",
                "input_schema": [{"name": "value", "type": "string", "required": True}],
                "output_schema": [{"name": "result", "type": "string"}],
                "nodes": [
                    {"id": "fmt", "type": "transform", "name": "格式化", "config": {"template": "结果：{value}"}, "output_schema": [{"name": "result", "type": "string"}]}
                ],
                "connections": [],
            }
            status, run = request("POST", "/api/run", {"workflow": workflow, "inputs": {"value": "本地离线"}})
            if status != 200 or run.get("context", {}).get("outputs", {}).get("result") != "结果：本地离线":
                raise RuntimeError(f"确定性工作流运行失败：{status}")
            status, exported = request("POST", "/api/export/html", {"workflow": workflow})
            if status != 200 or "<!doctype html>" not in exported.get("html", "") or key_value in exported.get("html", ""):
                raise RuntimeError("HTML 导出失败或包含 Key")

            print(json.dumps({
                "ok": True,
                "auth_required_by_default": True,
                "credential_encrypted_at_rest": True,
                "master_key_mode_0600": True,
                "offline_deterministic_workflow": True,
                "html_export_without_key": True,
                "temporary_data_removed_on_exit": True,
            }, ensure_ascii=False, indent=2))
            return 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
