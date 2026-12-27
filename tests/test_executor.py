"""Tests for the minimal QwQ workflow executor (no network)."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import (  # noqa: E402
    LLMRequestError,
    OfflineDemoAgent,
    offline_chat_completion,
    offline_demo_workflow,
)
from src.core.executor import (  # noqa: E402
    SafeExprError,
    evaluate_expression,
    execute_workflow,
)
from src.validators.execution_context_validator import (  # noqa: E402
    validate_execution_context,
)


class SequenceLLM:
    """Callable LLM stub returning queued texts or raising queued errors."""

    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.calls = 0

    def __call__(self, messages):
        self.calls += 1
        output = self._outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        return output


def _llm_workflow(strategy: str | None = None, max_retries: int | None = None) -> dict:
    workflow = {
        "id": "wf_llm",
        "name": "llm test",
        "version": "0.2.0",
        "nodes": [
            {
                "id": "n1",
                "type": "llm",
                "name": "LLM node",
                "config": {"prompt": "do it"},
                "output_schema": [{"name": "out", "type": "string"}],
            }
        ],
        "connections": [],
    }
    if strategy is not None:
        workflow["error_handling"] = {"strategy": strategy}
        if max_retries is not None:
            workflow["error_handling"]["max_retries"] = max_retries
    return workflow


def _branch_workflow(expression: str, true_label: str | None = None, false_label: str | None = None) -> dict:
    condition_config = {"expression": expression}
    if true_label is not None:
        condition_config["true_label"] = true_label
    if false_label is not None:
        condition_config["false_label"] = false_label
    return {
        "id": "wf_branch",
        "name": "branch test",
        "version": "0.2.0",
        "nodes": [
            {"id": "start", "type": "transform", "name": "Start", "config": {"template": "go"}},
            {"id": "check", "type": "condition", "name": "Check", "config": condition_config},
            {"id": "yes", "type": "transform", "name": "Yes", "config": {"template": "yes"}},
            {"id": "no", "type": "transform", "name": "No", "config": {"template": "no"}},
        ],
        "connections": [
            {"source": "start", "target": "check"},
            {"source": "check", "target": "yes", "label": "true"},
            {"source": "check", "target": "no", "label": "false"},
        ],
    }


class ExecutorTest(unittest.TestCase):
    def assert_context_valid(self, context: dict, workflow: dict) -> None:
        result = validate_execution_context(context, workflow)
        self.assertTrue(result.is_valid, msg=str(result.errors))

    def test_offline_demo_workflow_executes(self) -> None:
        workflow = offline_demo_workflow("分析用户反馈")
        context = execute_workflow(
            workflow, {"requirement": "分析用户反馈"}, llm_fn=offline_chat_completion
        )
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(context["workflow_id"], "wf_offline_demo")
        self.assertEqual(context["node_results"]["quality_check"]["status"], "succeeded")
        self.assertEqual(context["node_results"]["quality_check"]["branch_taken"], "pass")
        self.assertEqual(context["node_results"]["revise_result"]["status"], "skipped")
        self.assertIn("parse_requirement", context["execution_order"])
        self.assertNotIn("revise_result", context["execution_order"])
        self.assertIn("result", context["outputs"])
        self.assert_context_valid(context, workflow)

    def test_condition_false_branch_is_taken_and_other_skipped(self) -> None:
        workflow = _branch_workflow("1 == 2", true_label="true", false_label="false")
        context = execute_workflow(workflow, {}, llm_fn=None)
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(context["node_results"]["check"]["branch_taken"], "false")
        self.assertEqual(context["node_results"]["yes"]["status"], "skipped")
        self.assertEqual(context["node_results"]["no"]["status"], "succeeded")
        self.assert_context_valid(context, workflow)

    def test_condition_true_label_selects_first_edge(self) -> None:
        workflow = _branch_workflow("True", true_label="true", false_label="false")
        context = execute_workflow(workflow, {}, llm_fn=None)
        self.assertEqual(context["node_results"]["check"]["branch_taken"], "true")
        self.assertEqual(context["node_results"]["yes"]["status"], "succeeded")
        self.assertEqual(context["node_results"]["no"]["status"], "skipped")
        self.assert_context_valid(context, workflow)

    def test_condition_label_fallback_without_explicit_true_false_labels(self) -> None:
        workflow = _branch_workflow("True")
        context = execute_workflow(workflow, {}, llm_fn=None)
        self.assertEqual(context["node_results"]["check"]["branch_taken"], "true")
        self.assert_context_valid(context, workflow)

    def test_llm_retry_then_success_records_two_attempts(self) -> None:
        workflow = _llm_workflow(strategy="retry_then_fail", max_retries=1)
        llm = SequenceLLM([LLMRequestError("temporary failure"), '{"out": "done"}'])
        context = execute_workflow(workflow, {}, llm_fn=llm)
        result = context["node_results"]["n1"]
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(result["attempts"][0]["status"], "failed")
        self.assertEqual(result["attempts"][0]["error"]["code"], "LLM_REQUEST_FAILED")
        self.assertEqual(result["attempts"][1]["status"], "succeeded")
        self.assertEqual(result["outputs"], {"out": "done"})
        self.assertEqual(llm.calls, 2)
        self.assert_context_valid(context, workflow)

    def test_llm_failure_exhausts_retry_budget(self) -> None:
        workflow = _llm_workflow(strategy="retry_then_fail", max_retries=2)
        llm = SequenceLLM([LLMRequestError("e1"), LLMRequestError("e2"), LLMRequestError("e3")])
        context = execute_workflow(workflow, {}, llm_fn=llm)
        result = context["node_results"]["n1"]
        self.assertEqual(context["status"], "failed")
        self.assertEqual(len(result["attempts"]), 3)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(context["error"]["code"], "NODE_EXECUTION_FAILED")
        self.assertEqual(llm.calls, 3)
        self.assert_context_valid(context, workflow)

    def test_fail_fast_makes_single_attempt(self) -> None:
        workflow = _llm_workflow(strategy="fail_fast")
        llm = SequenceLLM([LLMRequestError("boom")])
        context = execute_workflow(workflow, {}, llm_fn=llm)
        self.assertEqual(len(context["node_results"]["n1"]["attempts"]), 1)
        self.assertEqual(context["status"], "failed")
        self.assert_context_valid(context, workflow)

    def test_non_retryable_error_is_not_retried(self) -> None:
        workflow = {
            "id": "wf_tool",
            "name": "tool test",
            "version": "0.2.0",
            "error_handling": {"strategy": "retry_then_fail", "max_retries": 5},
            "nodes": [
                {"id": "t", "type": "tool", "name": "T", "config": {"tool_name": "no_such_tool"}}
            ],
            "connections": [],
        }
        context = execute_workflow(workflow, {}, llm_fn=None)
        result = context["node_results"]["t"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["error"]["code"], "UNKNOWN_TOOL")
        self.assert_context_valid(context, workflow)

    def test_validation_node_failure_fails_workflow(self) -> None:
        workflow = {
            "id": "wf_validation",
            "name": "validation test",
            "version": "0.2.0",
            "nodes": [
                {
                    "id": "v",
                    "type": "validation",
                    "name": "Validate",
                    "config": {"expression": "len(items) > 0", "message": "items must not be empty"},
                }
            ],
            "connections": [],
        }
        context = execute_workflow(workflow, {"items": []}, llm_fn=None)
        self.assertEqual(context["status"], "failed")
        self.assertEqual(context["node_results"]["v"]["error"]["code"], "VALIDATION_FAILED")
        self.assert_context_valid(context, workflow)

    def test_transform_and_validation_succeed(self) -> None:
        workflow = {
            "id": "wf_transform",
            "name": "transform test",
            "version": "0.2.0",
            "nodes": [
                {
                    "id": "fmt",
                    "type": "transform",
                    "name": "Format",
                    "config": {"template": "hello {name}"},
                    "output_schema": [{"name": "greeting", "type": "string"}],
                },
                {
                    "id": "check",
                    "type": "validation",
                    "name": "Check",
                    "config": {"expression": "greeting == 'hello qwq'"},
                },
            ],
            "connections": [{"source": "fmt", "target": "check"}],
        }
        context = execute_workflow(workflow, {"name": "qwq"}, llm_fn=None)
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(context["node_results"]["fmt"]["outputs"], {"greeting": "hello qwq"})
        self.assert_context_valid(context, workflow)

    def test_safe_expression_supports_comprehension_and_dict_attributes(self) -> None:
        variables = {"risks": [{"severity": "low"}, {"severity": "high"}], "risk_count": 2}
        self.assertTrue(
            evaluate_expression(
                "risk_count >= 3 or any(r.severity == 'high' for r in risks)",
                variables,
            )
        )
        self.assertTrue(evaluate_expression("len(items) > 0", {"items": [1]}))
        with self.assertRaises(SafeExprError):
            evaluate_expression("__import__('os').system('echo hi')", {})
        with self.assertRaises(SafeExprError):
            evaluate_expression("unknown_variable > 0", {})

    def test_execution_order_and_all_nodes_covered(self) -> None:
        workflow = _branch_workflow("True", true_label="true", false_label="false")
        context = execute_workflow(workflow, {}, llm_fn=None)
        self.assertEqual(set(context["node_results"]), {"start", "check", "yes", "no"})
        self.assertEqual(context["execution_order"], ["start", "check", "yes"])
        self.assertEqual(context["node_results"]["no"]["status"], "skipped")
        self.assertIn("skip_reason", context["node_results"]["no"])

    def test_invalid_workflow_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            execute_workflow({"id": "x"}, {}, llm_fn=None)


class SequenceStreamLLM:
    """Streaming LLM stub yielding queued piece lists, raising queued errors."""

    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.calls = 0

    def __call__(self, messages):
        self.calls += 1
        output = self._outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        for piece in output:
            if isinstance(piece, Exception):
                raise piece
            yield piece


class ExecutorStreamTest(unittest.TestCase):
    def assert_context_valid(self, context: dict, workflow: dict) -> None:
        result = validate_execution_context(context, workflow)
        self.assertTrue(result.is_valid, msg=str(result.errors))

    def test_stream_events_and_aggregated_outputs(self) -> None:
        workflow = _llm_workflow()
        stream = SequenceStreamLLM([['{"out":', ' "str', 'eamed"}']])
        events = []
        context = execute_workflow(
            workflow, {}, llm_fn=None, llm_stream_fn=stream, on_event=events.append
        )
        types = [event["type"] for event in events]
        self.assertEqual(
            types,
            [
                "workflow_started",
                "node_started",
                "attempt_started",
                "node_token",
                "node_token",
                "node_token",
                "attempt_finished",
                "node_finished",
                "workflow_finished",
            ],
        )
        tokens = [event for event in events if event["type"] == "node_token"]
        self.assertEqual("".join(event["content"] for event in tokens), '{"out": "streamed"}')
        self.assertEqual({event["node_id"] for event in tokens}, {"n1"})
        self.assertEqual({event["attempt"] for event in tokens}, {1})
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(context["node_results"]["n1"]["outputs"], {"out": "streamed"})
        self.assert_context_valid(context, workflow)

    def test_without_stream_fn_uses_llm_fn_and_emits_no_tokens(self) -> None:
        workflow = _llm_workflow()
        llm = SequenceLLM(['{"out": "plain"}'])
        events = []
        context = execute_workflow(workflow, {}, llm_fn=llm, on_event=events.append)
        self.assertEqual(context["node_results"]["n1"]["outputs"], {"out": "plain"})
        self.assertEqual(llm.calls, 1)
        self.assertNotIn("node_token", [event["type"] for event in events])

    def test_mid_stream_failure_is_retried_and_partial_content_discarded(self) -> None:
        workflow = _llm_workflow(strategy="retry_then_fail", max_retries=1)
        stream = SequenceStreamLLM(
            [
                ['{"out": "par', LLMRequestError("connection dropped")],
                ['{"out": "ok"}'],
            ]
        )
        events = []
        context = execute_workflow(
            workflow, {}, llm_fn=None, llm_stream_fn=stream, on_event=events.append
        )
        result = context["node_results"]["n1"]
        self.assertEqual(context["status"], "succeeded")
        self.assertEqual(result["outputs"], {"out": "ok"})
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["attempts"][0]["status"], "failed")
        self.assertEqual(result["attempts"][0]["error"]["code"], "LLM_REQUEST_FAILED")
        tokens = [event for event in events if event["type"] == "node_token"]
        self.assertEqual([event["attempt"] for event in tokens], [1, 2])
        finishes = [event for event in events if event["type"] == "attempt_finished"]
        self.assertEqual([event["status"] for event in finishes], ["failed", "succeeded"])
        self.assertEqual(stream.calls, 2)
        self.assert_context_valid(context, workflow)

    def test_node_skipped_event_for_untaken_branch(self) -> None:
        workflow = _branch_workflow("1 == 2", true_label="true", false_label="false")
        events = []
        context = execute_workflow(workflow, {}, llm_fn=None, on_event=events.append)
        skipped = [event for event in events if event["type"] == "node_skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["node_id"], "yes")
        self.assertIn("reason", skipped[0])
        finished = [event for event in events if event["type"] == "node_finished"]
        condition_finish = [event for event in finished if event["node_id"] == "check"]
        self.assertEqual(condition_finish[0]["branch_taken"], "false")
        self.assert_context_valid(context, workflow)

    def test_events_stream_emits_thinking_and_aggregates_content_only(self) -> None:
        workflow = _llm_workflow()

        def events_fn(messages):
            return iter(
                [
                    {"type": "thinking", "text": "先想，"},
                    {"type": "thinking", "text": "再想。"},
                    {"type": "content", "text": '{"out":'},
                    {"type": "content", "text": ' "ok"}'},
                ]
            )

        events = []
        context = execute_workflow(
            workflow, {}, llm_fn=None, llm_events_fn=events_fn, on_event=events.append
        )
        thinking = [event for event in events if event["type"] == "node_thinking"]
        self.assertEqual("".join(event["content"] for event in thinking), "先想，再想。")
        self.assertEqual({event["node_id"] for event in thinking}, {"n1"})
        self.assertEqual({event["attempt"] for event in thinking}, {1})
        # Thinking never enters the parsed output.
        self.assertEqual(context["node_results"]["n1"]["outputs"], {"out": "ok"})
        self.assertEqual(context["status"], "succeeded")
        self.assert_context_valid(context, workflow)


class HttpToolSafetyTest(unittest.TestCase):
    def _http_workflow(self, url):
        return {
            "id": "wf_http",
            "name": "http safety",
            "version": "0.2.0",
            "nodes": [
                {
                    "id": "fetch",
                    "type": "tool",
                    "name": "Fetch",
                    "config": {"tool_name": "http_get", "url": url},
                    "output_schema": [{"name": "text", "type": "string"}],
                }
            ],
            "connections": [],
        }

    def test_http_get_blocks_loopback(self) -> None:
        context = execute_workflow(
            self._http_workflow("http://127.0.0.1:8765/"),
            {},
            llm_fn=offline_chat_completion,
        )
        self.assertEqual(context["status"], "failed")
        result = context["node_results"]["fetch"]
        self.assertEqual(result["attempts"][0]["error"]["code"], "SSRF_BLOCKED")

    def test_http_get_blocks_localhost_name(self) -> None:
        context = execute_workflow(
            self._http_workflow("http://localhost:8765/"),
            {},
            llm_fn=offline_chat_completion,
        )
        self.assertEqual(context["status"], "failed")
        result = context["node_results"]["fetch"]
        self.assertEqual(result["attempts"][0]["error"]["code"], "SSRF_BLOCKED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
