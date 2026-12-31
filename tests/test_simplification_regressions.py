from __future__ import annotations

import json
import os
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

from src.core.executor import execute_workflow  # noqa: E402
from src.validators import workflow_validator as wv  # noqa: E402
from src.web.server import QwQHandler, QwQHTTPServer  # noqa: E402


def simple_workflow() -> dict:
    return {
        "id": "wf_simple_ui_reuse",
        "name": "导入导出简化回归工作流",
        "version": "0.2.0",
        "input_schema": [{"name": "text", "type": "string", "required": True}],
        "output_schema": [{"name": "result", "type": "string"}],
        "nodes": [
            {
                "id": "format",
                "type": "transform",
                "name": "格式化",
                "config": {"template": "处理结果：{text}"},
                "output_schema": [{"name": "result", "type": "string"}],
            }
        ],
        "connections": [],
        "error_handling": {"strategy": "fail_fast", "max_retries": 0},
    }


class OptimizedValidationAndExecutionTest(unittest.TestCase):
    def test_schema_cache_reuses_file_and_invalidates_on_mtime_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            schema_path = Path(tmp) / "schema.json"
            schema = json.loads(
                (PROJECT_ROOT / "src/schemas/workflow.schema.json").read_text(encoding="utf-8")
            )
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            first = wv.load_schema(schema_path)
            self.assertEqual(first["title"], schema["title"])
            real_open = Path.open
            with mock.patch.object(Path, "open", side_effect=AssertionError("cache should avoid file read")):
                second = wv.load_schema(schema_path)
                self.assertIs(first, second)
            wv._load_schema_cached.cache_clear()
            schema["title"] = "更新后的 schema 标题"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            current_mtime = schema_path.stat().st_mtime_ns
            os.utime(schema_path, ns=(current_mtime + 2_000_000_000, current_mtime + 2_000_000_000))
            changed = wv.load_schema(schema_path)
            self.assertEqual(changed["title"], "更新后的 schema 标题")
            self.assertIsInstance(real_open, object)

    def test_prevalidated_flag_skips_duplicate_ir_validation_with_same_outputs(self) -> None:
        wf = simple_workflow()
        with mock.patch(
            "src.core.executor.validate_workflow", wraps=wv.validate_workflow
        ) as validator:
            default_result = execute_workflow(wf, {"text": "原文"})
            self.assertEqual(validator.call_count, 1)
            validator.reset_mock()
            fast_result = execute_workflow(
                wf, {"text": "原文"}, validate_ir=False
            )
            self.assertEqual(validator.call_count, 0)
        self.assertEqual(default_result["status"], fast_result["status"])
        self.assertEqual(default_result["outputs"], fast_result["outputs"])
        self.assertEqual(default_result["execution_order"], fast_result["execution_order"])
        for node_id in default_result["node_results"]:
            self.assertEqual(
                default_result["node_results"][node_id]["outputs"],
                fast_result["node_results"][node_id]["outputs"],
            )
            self.assertEqual(
                default_result["node_results"][node_id]["status"],
                fast_result["node_results"][node_id]["status"],
            )

    def test_run_server_keeps_runtime_validation_but_not_duplicate_ir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {"QWQ_AUTH_DISABLED": "1", "QWQ_DATA_DIR": tmp, "no_proxy": "*", "NO_PROXY": "*"},
            clear=False,
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_address[1]}/api/run",
                    data=json.dumps({"workflow": simple_workflow(), "inputs": {"text": "测试"}}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with mock.patch(
                    "src.validators.node_config_validator.validate_workflow",
                    wraps=wv.validate_workflow,
                ) as ir_check, mock.patch(
                    "src.core.executor.validate_workflow",
                    wraps=wv.validate_workflow,
                ) as executor_check:
                    with opener.open(request, timeout=10) as response:
                        data = json.load(response)
                self.assertEqual(ir_check.call_count, 1)
                self.assertEqual(executor_check.call_count, 0)
                self.assertEqual(data["context"]["outputs"]["result"], "处理结果：测试")
            finally:
                server.shutdown()
                server.server_close()

    def test_server_listen_backlog_supports_burst(self) -> None:
        self.assertGreaterEqual(QwQHTTPServer.request_queue_size, 128)

    def test_calculator_custom_numeric_output_stays_numeric_for_condition(self) -> None:
        wf = {
            "id": "wf_calc_numeric",
            "name": "数值链路",
            "version": "0.2.0",
            "input_schema": [{"name": "score", "type": "number", "required": True}],
            "output_schema": [{"name": "result", "type": "string"}],
            "nodes": [
                {
                    "id": "calc", "type": "tool", "name": "加分",
                    "config": {"tool_name": "calculator", "expression": "score + 5"},
                    "output_schema": [{"name": "adjusted", "type": "number"}],
                },
                {
                    "id": "check", "type": "condition", "name": "判断",
                    "config": {"expression": "adjusted >= 60", "true_label": "pass", "false_label": "fail"},
                },
                {
                    "id": "pass_node", "type": "transform", "name": "通过",
                    "config": {"template": "调整后 {adjusted} 分"},
                    "output_schema": [{"name": "result", "type": "string"}],
                },
                {
                    "id": "fail_node", "type": "transform", "name": "未通过",
                    "config": {"template": "未通过 {adjusted}"},
                    "output_schema": [{"name": "result", "type": "string"}],
                },
            ],
            "connections": [
                {"source": "calc", "target": "check"},
                {"source": "check", "target": "pass_node", "label": "pass"},
                {"source": "check", "target": "fail_node", "label": "fail"},
            ],
        }
        result = execute_workflow(wf, {"score": 55})
        self.assertEqual(result["status"], "succeeded", msg=str(result))
        self.assertEqual(result["node_results"]["calc"]["outputs"]["adjusted"], 60)
        self.assertIsInstance(result["node_results"]["calc"]["outputs"]["adjusted"], int)
        self.assertEqual(result["outputs"]["result"], "调整后 60 分")


class OriginalUiContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="qwq-ui-contract-")
        self.env = mock.patch.dict(
            os.environ,
            {"QWQ_AUTH_DISABLED": "1", "QWQ_DATA_DIR": self.tmp.name, "no_proxy": "*", "NO_PROXY": "*"},
            clear=False,
        )
        self.env.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.env.stop()
        self.tmp.cleanup()

    def get(self, path: str) -> str:
        with self.opener.open(self.base + path, timeout=10) as response:
            return response.read().decode("utf-8")

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_original_ui_contract_restored_and_backend_reuse_kept(self) -> None:
        index = self.get("/")
        for marker in ("hero-art", "今天想自动化什么", 'id="requirement"', 'id="generateBtn"', "/app.js"):
            self.assertIn(marker, index)
        self.assertNotIn("chatThread", index)
        self.assertNotIn("/simple.css", index)
        self.assertNotIn("/guide.js", index)
        try_page = self.get("/try")
        for marker in ("graphContainer", "nodeForm", "runBtn", "saveBtn", "exportHtmlBtn"):
            self.assertIn(marker, try_page)
        workflows = self.get("/workflows")
        self.assertNotIn("importJsonInput", workflows)
        workflows_js = self.get("/workflows.js")
        self.assertNotIn("importJsonFile", workflows_js)
        self.assertIn("openWorkflow", workflows_js)

    def test_saved_workflow_backup_round_trip_and_html_reuse(self) -> None:
        wf = simple_workflow()
        status, saved = self.post(
            "/api/workflows", {"workflow": wf, "requirement": "复用测试", "layout": {"format": {"x": 20, "y": 30}}}
        )
        self.assertEqual(status, 200)
        code, backup = self.post("/api/export/html", {"workflow": wf})
        self.assertEqual(code, 200)
        self.assertIn("<!doctype html>", backup["html"])
        self.assertNotIn("sk-", backup["html"])
        backup_json = {
            "format": "qwq.workflow.backup",
            "backup_version": 1,
            "workflow": wf,
            "requirement": "复用测试",
            "layout": {"format": {"x": 20, "y": 30}},
        }
        imported_wf = backup_json["workflow"]
        status, restored = self.post(
            "/api/workflows",
            {"workflow": imported_wf, "requirement": backup_json["requirement"], "layout": backup_json["layout"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(restored["ok"])
        self.assertEqual(wf, imported_wf)


if __name__ == "__main__":
    unittest.main()
