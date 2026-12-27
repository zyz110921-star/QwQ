from __future__ import annotations

import copy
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

from src.agents.workflow_ir_agent import offline_demo_workflow  # noqa: E402
from src.core.pipeline import generate_and_validate  # noqa: E402
from src.validators.node_config_validator import (  # noqa: E402
    TOOL_WHITELIST,
    validate_node_configs,
    validate_runtime_workflow,
)
from src.web.server import QwQHandler  # noqa: E402


def wrap(nodes: list[dict], connections: list[dict]) -> dict:
    return {
        "id": "wf_cfg",
        "name": "config test",
        "version": "0.2.0",
        "nodes": nodes,
        "connections": connections,
    }


class NodeConfigValidatorTest(unittest.TestCase):
    def assert_has(self, workflow: dict, code: str, path: str | None = None) -> list:
        result = validate_runtime_workflow(workflow)
        self.assertFalse(result.is_valid, f"expected invalid for {code}")
        matches = [e for e in result.errors if e.code == code]
        self.assertTrue(matches, f"missing {code}; got {result.errors}")
        if path is not None:
            self.assertTrue(
                any(e.path == path for e in matches),
                f"expected path {path}; got {[(e.code, e.path) for e in result.errors]}",
            )
        return matches

    def assert_ok(self, workflow: dict) -> None:
        result = validate_runtime_workflow(workflow)
        self.assertTrue(result.is_valid, msg=str(result.errors))

    def test_llm_requires_non_empty_prompt(self) -> None:
        for config in ({}, {"prompt": ""}, {"prompt": "   "}, {"prompt": 123}):
            wf = wrap([{"id": "n1", "type": "llm", "name": "总结", "config": config}], [])
            issues = self.assert_has(wf, "MISSING_LLM_PROMPT", "/nodes/0/config/prompt")
            self.assertIn("总结", issues[0].message)

    def test_llm_accepts_prompt_template(self) -> None:
        wf = wrap(
            [{"id": "n1", "type": "llm", "name": "总结", "config": {"prompt_template": "分析 {text}"}}],
            [],
        )
        wf["input_schema"] = [{"name": "text", "type": "string"}]
        self.assert_ok(wf)

    def test_tool_requires_whitelisted_tool_name(self) -> None:
        wf_missing = wrap([{"id": "t1", "type": "tool", "name": "工具", "config": {}}], [])
        self.assert_has(wf_missing, "MISSING_TOOL_NAME", "/nodes/0/config/tool_name")

        wf_unknown = wrap(
            [{"id": "t1", "type": "tool", "name": "搜索", "config": {"tool_name": "web_search"}}], []
        )
        issues = self.assert_has(wf_unknown, "UNKNOWN_TOOL_NAME", "/nodes/0/config/tool_name")
        for tool in TOOL_WHITELIST:
            self.assertIn(tool, issues[0].message)

    def test_tool_parameters_aligned_with_runtime(self) -> None:
        bad_cases = [
            ({"tool_name": "calculator"}, "expression"),
            ({"tool_name": "calculator", "expression": " "}, "expression"),
            ({"tool_name": "json_pick"}, "path"),
            ({"tool_name": "http_get"}, "url"),
            ({"tool_name": "http_get", "url": "example.com/data"}, "url"),
        ]
        for config, field in bad_cases:
            with self.subTest(config=config):
                wf = wrap([{"id": "t", "type": "tool", "name": "T", "config": config}], [])
                self.assert_has(wf, "INVALID_TOOL_PARAMS", f"/nodes/0/config/{field}")

        good_cases = [
            {"tool_name": "echo"},
            {"tool_name": "now"},
            {"tool_name": "calculator", "expression": "len(items) > 0"},
            {"tool_name": "json_pick", "path": "data.items.0"},
            {"tool_name": "json_pick", "key": "data.title"},
            {"tool_name": "http_get", "url": "https://example.com/api"},
            {"tool_name": "http_get", "url": "http://example.com/{id}"},
        ]
        for config in good_cases:
            with self.subTest(config=config):
                wf = wrap([{"id": "t", "type": "tool", "name": "T", "config": config}], [])
                if "{" in config.get("url", ""):
                    wf["input_schema"] = [{"name": "id", "type": "string"}]
                self.assert_ok(wf)

    def test_condition_labels_must_match_outgoing_edges(self) -> None:
        base_nodes = [
            {"id": "c", "type": "condition", "name": "质检", "config": {}},
            {"id": "a", "type": "transform", "name": "A", "config": {}},
            {"id": "b", "type": "transform", "name": "B", "config": {}},
        ]
        edges = [
            {"source": "c", "target": "a", "label": "pass"},
            {"source": "c", "target": "b", "label": "fail"},
        ]
        missing_cfg = copy.deepcopy(base_nodes)
        missing_cfg[0]["config"] = {"expression": "ok > 0"}
        wf_missing = wrap(missing_cfg, edges)
        self.assert_has(wf_missing, "MISSING_CONDITION_TRUE_LABEL", "/nodes/0/config/true_label")
        self.assert_has(wf_missing, "MISSING_CONDITION_FALSE_LABEL", "/nodes/0/config/false_label")

        mismatch_nodes = copy.deepcopy(base_nodes)
        mismatch_nodes[0]["config"] = {
            "expression": "ok > 0",
            "true_label": "yes",
            "false_label": "fail",
        }
        wf_mismatch = wrap(mismatch_nodes, edges)
        issues = self.assert_has(
            wf_mismatch, "CONDITION_TRUE_LABEL_MISMATCH", "/nodes/0/config/true_label"
        )
        self.assertNotIn(
            "MISSING_CONDITION_FALSE_LABEL",
            [e.code for e in validate_runtime_workflow(wf_mismatch).errors],
        )
        self.assertIn("'pass'", issues[0].message)
        self.assertIn("'fail'", issues[0].message)

        ok_nodes = copy.deepcopy(mismatch_nodes)
        ok_nodes[0]["config"]["true_label"] = "pass"
        self.assert_ok(wrap(ok_nodes, edges))

        no_expr = copy.deepcopy(ok_nodes)
        no_expr[0]["config"]["expression"] = ""
        self.assert_has(wrap(no_expr, edges), "MISSING_CONDITION_EXPRESSION", "/nodes/0/config/expression")

    def test_all_problems_reported_together_and_malformed_safe(self) -> None:
        wf = wrap(
            [
                {"id": "l", "type": "llm", "name": "L", "config": {"prompt": ""}},
                {"id": "t", "type": "tool", "name": "T", "config": {"tool_name": "bad_tool"}},
            ],
            [{"source": "l", "target": "t"}],
        )
        result = validate_runtime_workflow(wf)
        codes = {issue.code for issue in result.errors}
        self.assertIn("MISSING_LLM_PROMPT", codes)
        self.assertIn("UNKNOWN_TOOL_NAME", codes)

        self.assertEqual(validate_node_configs({}), ())
        self.assertEqual(validate_node_configs({"nodes": "not-a-list"}), ())
        self.assertEqual(
            validate_node_configs({"nodes": [{"type": "llm", "config": None}]}), ()
        )

    def test_offline_demo_passes_runtime_config_validation(self) -> None:
        self.assert_ok(offline_demo_workflow("分析用户反馈"))


class PipelineConfigRepairTest(unittest.TestCase):
    def test_invalid_tool_config_is_repaired_via_feedback(self) -> None:
        bad = wrap(
            [
                {"id": "t1", "type": "tool", "name": "检索", "config": {"tool_name": "web_search"}},
            ],
            [],
        )
        good = copy.deepcopy(bad)
        good["nodes"][0]["config"] = {"tool_name": "echo"}

        class Agent:
            mode = "llm"

            def __init__(self) -> None:
                self.feedbacks = []

            def generate(self, requirement, feedback=None):
                self.feedbacks.append(feedback)
                return copy.deepcopy(bad if len(self.feedbacks) == 1 else good)

        agent = Agent()
        result = generate_and_validate("做个测试", agent)
        self.assertTrue(result.is_valid, msg=str(result.errors))
        self.assertEqual(result.attempts, 2)
        self.assertIsNone(agent.feedbacks[0])
        self.assertIn("UNKNOWN_TOOL_NAME", agent.feedbacks[1])


class NodeConfigHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._tmp.name
        os.environ["QWQ_AUTH_DISABLED"] = "1"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()
        self._env_patch.stop()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            data = json.loads(exc.read().decode("utf-8"))
            exc.close()
            return exc.code, data

    def test_validate_endpoint_reports_config_errors(self) -> None:
        wf = wrap(
            [{"id": "t", "type": "tool", "name": "检索", "config": {"tool_name": "not_a_tool"}}],
            [],
        )
        status, data = self._post("/api/validate", {"workflow": wf})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["validation"]["is_valid"])
        self.assertIn("UNKNOWN_TOOL_NAME", [e["code"] for e in data["validation"]["errors"]])

    def test_run_endpoints_block_before_execute_workflow(self) -> None:
        wf = wrap(
            [{"id": "l", "type": "llm", "name": "写作", "config": {"prompt": ""}}],
            [],
        )
        for route in ("/api/run", "/api/run/stream"):
            with mock.patch("src.web.server.execute_workflow") as run_mock:
                status, data = self._post(route, {"workflow": wf, "inputs": {}})
            self.assertEqual(status, 400, msg=route)
            self.assertFalse(data["ok"])
            self.assertFalse(data["validation"]["is_valid"])
            self.assertIn("MISSING_LLM_PROMPT", [e["code"] for e in data["validation"]["errors"]])
            run_mock.assert_not_called()

    def test_valid_workflow_still_runs(self) -> None:
        wf = offline_demo_workflow("分析用户反馈")
        status, data = self._post("/api/run", {"workflow": wf, "inputs": {"requirement": "测试"}})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["context"]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
