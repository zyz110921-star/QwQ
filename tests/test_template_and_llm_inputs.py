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

from src.core.executor import (  # noqa: E402
    LLM_CONTEXT_CHAR_LIMIT,
    execute_workflow,
    extract_template_paths,
    render_template,
)
from src.validators.node_config_validator import validate_runtime_workflow  # noqa: E402
from src.web.server import QwQHandler  # noqa: E402


def wrap(nodes: list[dict], connections: list[dict], inputs: list[dict] | None = None) -> dict:
    wf = {
        "id": "wf_tpl",
        "name": "tpl test",
        "version": "0.2.0",
        "nodes": nodes,
        "connections": connections,
        "error_handling": {"strategy": "retry_then_fail", "max_retries": 3},
    }
    if inputs is not None:
        wf["input_schema"] = inputs
    return wf


class TemplatePathTest(unittest.TestCase):
    def test_extract_template_paths_dedupes(self) -> None:
        paths = extract_template_paths("{a.b.0.c} 与 {{ a.b }} 和 {top}")
        self.assertEqual(paths, ["a.b.0.c", "a.b", "top"])
        self.assertEqual(extract_template_paths('{"a": 1}'), [])

    def test_dot_paths_and_list_indices(self) -> None:
        data = {"user": {"tags": [{"name": "语文"}, {"name": "数学"}]}, "zero": 0, "flag": False, "empty_list": [], "empty_obj": {}}
        out = render_template("{user.tags.0.name}/{{user.tags.1.name}}/{zero}/{flag}/{empty_list}/{empty_obj}", data)
        self.assertEqual(out, '语文/数学/0/False/[]/{}')

    def test_missing_path_raises_not_found(self) -> None:
        from src.core.executor import NodeExecutionError

        with self.assertRaises(NodeExecutionError) as ctx:
            render_template("{user.tags.5.name}", {"user": {"tags": []}})
        self.assertEqual(ctx.exception.code, "TEMPLATE_PATH_NOT_FOUND")
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("user.tags.5.name", str(ctx.exception))

    def test_none_and_blank_string_raise_empty(self) -> None:
        from src.core.executor import NodeExecutionError

        for bad in (None, "", "   "):
            with self.subTest(bad=bad):
                with self.assertRaises(NodeExecutionError) as ctx:
                    render_template("前置：{x.a}", {"x": {"a": bad}})
                self.assertEqual(ctx.exception.code, "TEMPLATE_VALUE_EMPTY")
                self.assertIn("x.a", str(ctx.exception))


class RuntimeWorkflowTemplateTest(unittest.TestCase):
    def test_transform_resolves_nested_path_from_workflow_input(self) -> None:
        wf = wrap(
            [
                {
                    "id": "fmt",
                    "type": "transform",
                    "name": "拼接",
                    "config": {"template": "第一章：{book.chapters.0.title}，共 {book.chapters.0.pages} 页"},
                    "output_schema": [{"name": "brief", "type": "string"}],
                }
            ],
            [],
            [{"name": "book", "type": "object"}],
        )
        ctx = execute_workflow(wf, {"book": {"chapters": [{"title": "劝学", "pages": 12}]}})
        self.assertEqual(ctx["status"], "succeeded", msg=str(ctx))
        self.assertEqual(ctx["outputs"]["brief"], "第一章：劝学，共 12 页")

    def test_missing_template_path_fails_node_without_retry(self) -> None:
        wf = wrap(
            [
                {
                    "id": "fmt",
                    "type": "transform",
                    "name": "拼接",
                    "config": {"template": "{a.missing_key}"},
                }
            ],
            [],
            [{"name": "a", "type": "object"}],
        )
        ctx = execute_workflow(wf, {"a": {"other": 1}})
        self.assertEqual(ctx["status"], "failed")
        node_res = ctx["node_results"]["fmt"]
        self.assertEqual(node_res["status"], "failed")
        self.assertEqual(node_res["error"]["code"], "TEMPLATE_PATH_NOT_FOUND")
        self.assertEqual(len(node_res["attempts"]), 1, "non-retryable template error must not retry")

    def test_llm_prompt_template_uses_point_path(self) -> None:
        seen = []

        def fake_llm(messages):
            seen.append(messages)
            return "ok"

        wf = wrap(
            [
                {
                    "id": "l",
                    "type": "llm",
                    "name": "点评",
                    "config": {"prompt_template": "请点评这篇课文：{materials.lesson}"},
                }
            ],
            [],
            [{"name": "materials", "type": "object"}],
        )
        ctx = execute_workflow(wf, {"materials": {"lesson": "岳阳楼记"}}, llm_fn=fake_llm)
        self.assertEqual(ctx["status"], "succeeded")
        self.assertIn("请点评这篇课文：岳阳楼记", seen[0][-1]["content"])


class LlmInputFilteringTest(unittest.TestCase):
    def run_with_inputs(self, input_schema, scope_inputs):
        captured = []

        def fake_llm(messages):
            captured.append(messages)
            return "done"

        node = {
            "id": "sum",
            "type": "llm",
            "name": "总结",
            "config": {"prompt": "总结要点"},
        }
        if input_schema is not None:
            node["input_schema"] = input_schema
        wf = wrap([node], [])
        ctx = execute_workflow(wf, scope_inputs, llm_fn=fake_llm)
        return ctx, captured

    def test_only_declared_fields_are_sent(self) -> None:
        ctx, captured = self.run_with_inputs(
            [{"name": "title", "type": "string", "required": True}],
            {"title": "《赤壁赋》", "unrelated_big_text": "绝密无关内容XYZ"},
        )
        self.assertEqual(ctx["status"], "succeeded")
        user_msg = captured[0][-1]["content"]
        self.assertIn("《赤壁赋》", user_msg)
        self.assertNotIn("unrelated_big_text", user_msg)
        self.assertNotIn("绝密无关内容XYZ", user_msg)
        self.assertIn("input_schema", user_msg)

    def test_undeclared_input_schema_keeps_scope_compatibility(self) -> None:
        ctx, captured = self.run_with_inputs(None, {"foo": "bar"})
        self.assertEqual(ctx["status"], "succeeded")
        self.assertIn("bar", captured[0][-1]["content"])

    def test_required_missing_or_null_fails_before_llm_call(self) -> None:
        for inputs in ({}, {"summary": None}):
            with self.subTest(inputs=inputs):
                ctx, captured = self.run_with_inputs(
                    [{"name": "summary", "type": "string", "required": True}],
                    dict(inputs),
                )
                self.assertEqual(ctx["status"], "failed")
                self.assertEqual(captured, [], "LLM must not be called when required input is missing")
                err = ctx["node_results"]["sum"]["error"]
                self.assertEqual(err["code"], "MISSING_REQUIRED_INPUT")
                self.assertIn("summary", err["message"])
                self.assertEqual(len(ctx["node_results"]["sum"]["attempts"]), 1)

    def test_required_zero_and_false_are_not_missing(self) -> None:
        ctx, captured = self.run_with_inputs(
            [{"name": "n", "type": "number", "required": True}, {"name": "b", "type": "boolean", "required": True}],
            {"n": 0, "b": False},
        )
        self.assertEqual(ctx["status"], "succeeded")
        self.assertIn("0", captured[0][-1]["content"])


class ContextTruncationTest(unittest.TestCase):
    def test_long_list_truncated_with_valid_json_and_notice(self) -> None:
        from src.core.executor import _limited_context_json

        big_list = [{"idx": i, "text": "字" * 80} for i in range(100)]
        data = {"title": "短标题", "items": big_list}
        out = _limited_context_json(data, limit=2000)
        marker = "\n\n[数据截断提示："
        self.assertIn(marker, out)
        json_part, notice_part = out.split("\n\n[数据截断提示：", 1)
        parsed = json.loads(json_part)
        self.assertEqual(parsed["title"], "短标题")
        self.assertIsInstance(parsed["items"], list)
        self.assertGreater(len(parsed["items"]), 0)
        self.assertLess(len(parsed["items"]), len(big_list))
        self.assertLessEqual(len(json_part), 2000)
        self.assertIn("不完整", notice_part)
        self.assertIn("items", notice_part)

    def test_long_string_partially_kept(self) -> None:
        from src.core.executor import _limited_context_json

        out = _limited_context_json({"doc": "甲" * 5000}, limit=800)
        json_part, notice_part = out.split("\n\n[数据截断提示：", 1)
        parsed = json.loads(json_part)
        self.assertIn("…[已截断]", parsed["doc"])
        self.assertLess(len(parsed["doc"]), 5000)
        self.assertLessEqual(len(json_part), 800)
        self.assertIn("字符串已截断", notice_part)

    def test_short_context_has_no_notice(self) -> None:
        from src.core.executor import _limited_context_json

        out = _limited_context_json({"a": 1}, limit=8000)
        self.assertEqual(json.loads(out), {"a": 1})
        self.assertNotIn("截断", out)

    def test_llm_end_to_end_receives_truncation_notice(self) -> None:
        captured = []

        def fake_llm(messages):
            captured.append(messages)
            return "ok"

        wf = wrap(
            [
                {
                    "id": "l",
                    "type": "llm",
                    "name": "阅读",
                    "config": {"prompt": "总结"},
                    "input_schema": [{"name": "long_doc", "type": "string"}],
                }
            ],
            [],
            [{"name": "long_doc", "type": "string"}],
        )
        ctx = execute_workflow(wf, {"long_doc": "内容" * (LLM_CONTEXT_CHAR_LIMIT + 500)}, llm_fn=fake_llm)
        self.assertEqual(ctx["status"], "succeeded")
        self.assertIn("[数据截断提示：", captured[0][-1]["content"])


class StaticTemplatePrecheckTest(unittest.TestCase):
    def test_unknown_template_variable_blocked_before_execution(self) -> None:
        wf = wrap(
            [
                {
                    "id": "fmt",
                    "type": "transform",
                    "name": "格式化",
                    "config": {"template": "标题：{titel}，内容：{payload.title}"},
                }
            ],
            [],
            [{"name": "payload", "type": "object"}],
        )
        result = validate_runtime_workflow(wf)
        self.assertFalse(result.is_valid)
        unknown = [e for e in result.errors if e.code == "UNKNOWN_TEMPLATE_VARIABLE"]
        self.assertEqual(len(unknown), 1)
        self.assertEqual(unknown[0].path, "/nodes/0/config/template")
        self.assertIn("titel", unknown[0].message)
        self.assertIn("payload", unknown[0].message)

    def test_declared_output_schema_root_checked(self) -> None:
        nodes = [
            {
                "id": "gen",
                "type": "llm",
                "name": "生成",
                "config": {"prompt": "写"},
                "output_schema": [{"name": "draft", "type": "object"}],
            },
            {
                "id": "fmt",
                "type": "transform",
                "name": "整理",
                "config": {"template": "{draft.summary}"},
            },
        ]
        wf = wrap(nodes, [{"source": "gen", "target": "fmt"}])
        self.assertTrue(validate_runtime_workflow(wf).is_valid)

        nodes[1]["config"]["template"] = "{wrong_root.summary}"
        bad = validate_runtime_workflow(wrap(nodes, [{"source": "gen", "target": "fmt"}]))
        self.assertFalse(bad.is_valid)
        self.assertIn("UNKNOWN_TEMPLATE_VARIABLE", [e.code for e in bad.errors])

    def test_unknown_llm_without_output_schema_not_false_blocked_statically(self) -> None:
        nodes = [
            {"id": "gen", "type": "llm", "name": "自由输出", "config": {"prompt": "写"}},
            {"id": "fmt", "type": "transform", "name": "整理", "config": {"template": "{custom_field}"}},
        ]
        wf = wrap(nodes, [{"source": "gen", "target": "fmt"}])
        self.assertNotIn(
            "UNKNOWN_TEMPLATE_VARIABLE",
            [e.code for e in validate_runtime_workflow(wf).errors],
        )


class TemplatePrecheckHttpTest(unittest.TestCase):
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

    def test_api_run_blocks_unknown_template_variable_without_executing(self) -> None:
        wf = wrap(
            [{"id": "fmt", "type": "transform", "name": "格式化", "config": {"template": "{ghost}"}}],
            [],
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}/api/run",
            data=json.dumps({"workflow": wf, "inputs": {}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch("src.web.server.execute_workflow") as run_mock:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.opener.open(request, timeout=10)
        self.assertEqual(ctx.exception.code, 400)
        payload = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertIn("UNKNOWN_TEMPLATE_VARIABLE", [e["code"] for e in payload["validation"]["errors"]])
        run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
