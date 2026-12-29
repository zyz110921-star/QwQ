from __future__ import annotations

import contextvars
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import traceback
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core import storage  # noqa: E402
from src.web.server import QwQHTTPServer, QwQHandler  # noqa: E402


class _RecordingServer(QwQHTTPServer):
    def __init__(self, *args, **kwargs):
        self.server_errors: list[str] = []
        self._error_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def handle_error(self, request, client_address) -> None:
        with self._error_lock:
            self.server_errors.append(traceback.format_exc())


class _QuietHandler(QwQHandler):
    def log_message(self, *args) -> None:
        return


class ConcurrentSettingsSaveTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="qwq-settings-race-test-")
        self.data_dir = Path(self._tmp.name)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "QWQ_DATA_DIR": str(self.data_dir),
                "APP_MASTER_KEY": "0123456789abcdef" * 4,
                "no_proxy": "*",
                "NO_PROXY": "*",
            },
            clear=False,
        )
        self.env_patch.start()
        for key in (
            "QWQ_AUTH_DISABLED",
            "QWQ_LLM_API_KEY",
            "MOONSHOT_API_KEY",
            "MOONSHOTAI_CN_API_KEY",
            "QWQ_EXPORT_LOCAL_CORS",
        ):
            os.environ.pop(key, None)
        self.server = _RecordingServer(("127.0.0.1", 0), _QuietHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self._client_local = threading.local()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.env_patch.stop()
        self._tmp.cleanup()

    def request(self, method: str, path: str, payload=None, cookie: str = ""):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        opener = getattr(self._client_local, "opener", None)
        if opener is None:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            self._client_local.opener = opener
        try:
            with opener.open(request, timeout=30) as response:
                raw = response.read()
                return response.status, json.loads(raw), dict(response.headers), ""
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"raw": raw.decode("utf-8", "replace")}
            return exc.code, body, dict(exc.headers), ""
        except Exception as exc:
            return 0, {}, {}, f"{type(exc).__name__}: {exc}"

    def test_80_simultaneous_updates_zero_fail_and_fields_not_overwritten(self) -> None:
        self.assertEqual(storage.root_data_dir(), self.data_dir)
        self.assertNotEqual(self.data_dir, Path.home() / ".qwq")

        status, _, headers, _ = self.request(
            "POST",
            "/api/auth/setup",
            {"username": "race_test_owner", "password": "RaceTestPassword!234"},
        )
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        test_db = self.data_dir / "qwq.db"
        self.assertTrue(test_db.is_file())
        with sqlite3.connect(test_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT username FROM users").fetchone()[0], "race_test_owner"
            )

        baseline_status, _, _, _ = self.request(
            "POST",
            "/api/settings",
            {
                "model": "model-must-survive",
                "base_url": "https://api.moonshot.cn/v1",
                "timeout": 30,
                "read_timeout": 40,
                "max_tokens": 8000,
                "temperature": 0.5,
            },
            cookie,
        )
        self.assertEqual(baseline_status, 200)

        payloads: list[dict] = []
        for index in range(20):
            payloads.extend(
                [
                    {"timeout": 100 + index},
                    {"read_timeout": 200 + index},
                    {"max_tokens": 12000 + index},
                    {"temperature": round(index * 0.05, 2)},
                ]
            )
        self.assertEqual(len(payloads), 80)
        barrier = threading.Barrier(len(payloads))
        payload_var: contextvars.ContextVar = contextvars.ContextVar("test_payload")

        original_handler = QwQHandler._handle_save_settings

        def traced_handler(handler_self, data):
            token = payload_var.set(data)
            try:
                return original_handler(handler_self, data)
            finally:
                payload_var.reset(token)

        records: list[tuple[dict, dict, str]] = []
        record_lock = threading.Lock()
        real_replace = os.replace
        target_path = (self.data_dir / "users" / "1" / "settings.json").resolve()

        def recording_replace(source, destination):
            is_target = Path(destination).resolve() == target_path
            state = (
                json.loads(Path(source).read_text(encoding="utf-8")) if is_target else None
            )
            result = real_replace(source, destination)
            if is_target:
                with record_lock:
                    records.append((dict(payload_var.get()), state, str(source)))
            return result

        def one_save(payload):
            barrier.wait(timeout=20)
            code, body, _, transport_error = self.request(
                "POST", "/api/settings", payload, cookie
            )
            return payload, code, body, transport_error

        with (
            mock.patch.object(QwQHandler, "_handle_save_settings", traced_handler),
            mock.patch.object(storage.os, "replace", side_effect=recording_replace),
            ThreadPoolExecutor(max_workers=80) as pool,
        ):
            futures = [pool.submit(one_save, payload) for payload in payloads]
            outcomes = [future.result(timeout=45) for future in futures]

        failures = [
            (payload, code, transport_error or body)
            for payload, code, body, transport_error in outcomes
            if code != 200 or body.get("ok") is not True
        ]
        error_blob = "\n--- NEXT SERVER ERROR ---\n".join(self.server.server_errors)
        self.assertEqual(
            failures,
            [],
            "expected 80/80 HTTP 200, got failures: "
            + repr(failures[:10])
            + "\nSERVER TRACEBACKS:\n"
            + error_blob,
        )
        self.assertEqual(self.server.server_errors, [], error_blob)
        self.assertEqual(len(records), 80, f"expected 80 atomic commits, got {len(records)}")
        self.assertEqual(len({source for _, _, source in records}), 80, "temp paths reused")

        tracked_fields = ("timeout", "read_timeout", "max_tokens", "temperature")
        expected = {
            "timeout": 30.0,
            "read_timeout": 40.0,
            "max_tokens": 8000,
            "temperature": 0.5,
        }
        normalizers = {
            "timeout": float,
            "read_timeout": float,
            "max_tokens": int,
            "temperature": float,
        }
        for payload, state, _ in records:
            self.assertEqual(state.get("model"), "model-must-survive", state)
            self.assertEqual(state.get("base_url"), "https://api.moonshot.cn/v1", state)
            for field in tracked_fields:
                if field in payload:
                    value = normalizers[field](payload[field])
                    self.assertEqual(state.get(field), value, f"commit did not include own {payload}")
                    expected[field] = value

        saved_path = self.data_dir / "users" / "1" / "settings.json"
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        for field in tracked_fields:
            self.assertEqual(saved.get(field), expected[field], (field, saved, expected, records))
        self.assertEqual(saved.get("model"), "model-must-survive")
        self.assertEqual(saved.get("base_url"), "https://api.moonshot.cn/v1")
        self.assertEqual(stat.S_IMODE(saved_path.stat().st_mode) & 0o777, 0o600)
        self.assertEqual(list(saved_path.parent.glob("*.tmp")), [], "temporary files left behind")


if __name__ == "__main__":
    unittest.main()
