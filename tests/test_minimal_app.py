"""Tests for the minimal QwQ app: JSON extraction, pipeline, HTTP server.

These tests never call a real LLM.  They use ``OfflineDemoAgent`` and fake
agents so they are deterministic and fast.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import (  # noqa: E402
    LLMRequestError,
    OfflineDemoAgent,
    WorkflowParseError,
    build_system_prompt,
    extract_json_object,
    offline_demo_workflow,
)
from src.core.pipeline import (  # noqa: E402
    PipelineResult,
    generate_and_validate,
    generate_and_validate_stream,
)
from src.validators.workflow_validator import validate_workflow  # noqa: E402
from src.validators.node_config_validator import validate_runtime_workflow  # noqa: E402
from src.web.server import QwQHandler  # noqa: E402


class FakeAgent:
    """Deterministic agent that returns queued outputs or raises queued errors."""

    mode = "fake"

    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.calls = []

    def generate(self, requirement, feedback=None):
        self.calls.append((requirement, feedback))
        output = self._outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        return copy.deepcopy(output)


def _invalid_workflow() -> dict:
    """Offline workflow with condition labels removed (semantic error)."""

    workflow = copy.deepcopy(offline_demo_workflow("测试"))
    for connection in workflow["connections"]:
        if connection["source"] == "quality_check":
            connection.pop("label", None)
    return workflow


class FakeStreamingAgent:
    """Agent whose generate_stream yields queued text pieces."""

    mode = "fake-stream"

    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.calls = []

    def generate_stream(self, requirement, feedback=None):
        self.calls.append((requirement, feedback))
        output = self._outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        chunk = max(1, len(text) // 3)
        for index in range(0, len(text), chunk):
            yield text[index:index + chunk]


class FakeStreamingEventsAgent:
    """Agent whose generate_stream_events yields thinking + content pieces."""

    mode = "fake-events"

    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.calls = []

    def generate_stream_events(self, requirement, feedback=None):
        self.calls.append((requirement, feedback))
        output = self._outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        thinking, payload = output
        for piece in thinking:
            yield {"type": "thinking", "text": piece}
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        chunk = max(1, len(text) // 3)
        for index in range(0, len(text), chunk):
            yield {"type": "content", "text": text[index:index + chunk]}


def _sse_frames(raw: bytes) -> list:
    """Decode an SSE byte stream into (event, data) tuples."""

    frames = []
    for block in raw.decode("utf-8").split("\n\n"):
        block = block.strip("\n")
        if not block:
            continue
        event = ""
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        frames.append((event, json.loads("\n".join(data_lines))))
    return frames


class ExtractJsonTest(unittest.TestCase):
    def test_plain_json(self) -> None:
        self.assertEqual(extract_json_object('{"a": 1}'), {"a": 1})

    def test_fenced_json(self) -> None:
        text = '```json\n{"a": 2}\n```'
        self.assertEqual(extract_json_object(text), {"a": 2})

    def test_json_inside_prose(self) -> None:
        text = 'Here is the workflow:\n{"id": "x", "nodes": []}\nDone.'
        self.assertEqual(extract_json_object(text), {"id": "x", "nodes": []})

    def test_no_json_raises(self) -> None:
        with self.assertRaises(WorkflowParseError):
            extract_json_object("no json here")

    def test_empty_raises(self) -> None:
        with self.assertRaises(WorkflowParseError):
            extract_json_object("   ")


class OfflineDemoWorkflowTest(unittest.TestCase):
    def test_offline_workflow_is_valid(self) -> None:
        result = validate_workflow(offline_demo_workflow("分析用户反馈"))
        self.assertTrue(result.is_valid, msg=str(result.errors))

    def test_offline_workflow_has_condition_labels(self) -> None:
        workflow = offline_demo_workflow("x")
        labels = [c.get("label") for c in workflow["connections"] if c["source"] == "quality_check"]
        self.assertEqual(sorted(labels), ["fail", "pass"])


class PipelineTest(unittest.TestCase):
    def test_offline_agent_succeeds_in_one_attempt(self) -> None:
        result = generate_and_validate("分析用户反馈", OfflineDemoAgent())
        self.assertIsInstance(result, PipelineResult)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.mode, "offline-demo")
        self.assertEqual(result.workflow["id"], "wf_offline_demo")

    def test_repairs_after_validation_failure(self) -> None:
        agent = FakeAgent([_invalid_workflow(), offline_demo_workflow("ok")])
        result = generate_and_validate("测试需求", agent)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(agent.calls), 2)
        self.assertIsNone(agent.calls[0][1])
        self.assertIn("MISSING_BRANCH_LABEL", agent.calls[1][1])

    def test_reports_invalid_after_budget_exhausted(self) -> None:
        bad = _invalid_workflow()
        agent = FakeAgent([bad, copy.deepcopy(bad)])
        result = generate_and_validate("测试需求", agent, max_attempts=2)
        self.assertFalse(result.is_valid)
        self.assertEqual(result.attempts, 2)
        self.assertTrue(any(issue.code == "MISSING_BRANCH_LABEL" for issue in result.errors))
        self.assertEqual(result.workflow, bad)

    def test_retries_after_parse_error(self) -> None:
        agent = FakeAgent([WorkflowParseError("bad json"), offline_demo_workflow("ok")])
        result = generate_and_validate("测试需求", agent)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.attempts, 2)
        self.assertIn("JSON", agent.calls[1][1])

    def test_parse_errors_exhausted_reports_error(self) -> None:
        agent = FakeAgent([WorkflowParseError("bad json"), WorkflowParseError("still bad")])
        result = generate_and_validate("测试需求", agent)
        self.assertFalse(result.is_valid)
        self.assertIsNone(result.workflow)
        self.assertIn("JSON parse failed", result.error or "")

    def test_empty_requirement_rejected(self) -> None:
        with self.assertRaises(ValueError):
            generate_and_validate("   ", OfflineDemoAgent())


class PipelineStreamTest(unittest.TestCase):
    def _events(self, requirement, agent, **kwargs):
        return list(generate_and_validate_stream(requirement, agent, **kwargs))

    def test_streams_tokens_and_final_result(self) -> None:
        workflow = offline_demo_workflow("分析用户反馈")
        agent = FakeStreamingAgent([workflow])
        events = self._events("分析用户反馈", agent)

        types = [event["type"] for event in events]
        self.assertEqual("status", types[0])
        self.assertEqual("result", types[-1])
        self.assertIn("token", types)
        self.assertIn(
            {"type": "status", "stage": "validating", "attempt": 1},
            events,
        )

        streamed_text = "".join(event["content"] for event in events if event["type"] == "token")
        self.assertEqual(json.dumps(workflow, ensure_ascii=False), streamed_text)

        result = events[-1]["result"]
        self.assertIsInstance(result, PipelineResult)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.mode, "fake-stream")

    def test_repairs_after_validation_failure_with_status_events(self) -> None:
        agent = FakeStreamingAgent([_invalid_workflow(), offline_demo_workflow("ok")])
        events = self._events("测试需求", agent)

        status_events = [e for e in events if e["type"] == "status" and e["stage"] == "generating"]
        self.assertEqual([1, 2], [e["attempt"] for e in status_events])
        self.assertEqual(2, len(agent.calls))
        self.assertIsNone(agent.calls[0][1])
        self.assertIn("MISSING_BRANCH_LABEL", agent.calls[1][1])
        self.assertTrue(events[-1]["result"].is_valid)

    def test_retries_after_streamed_parse_error(self) -> None:
        agent = FakeStreamingAgent(["not json at all", offline_demo_workflow("ok")])
        events = self._events("测试需求", agent)
        self.assertTrue(events[-1]["result"].is_valid)
        self.assertIn("JSON", agent.calls[1][1])

    def test_transport_error_propagates(self) -> None:
        agent = FakeStreamingAgent([LLMRequestError("stream broke")])
        with self.assertRaises(LLMRequestError):
            self._events("测试需求", agent)

    def test_agent_without_generate_stream_emits_no_tokens(self) -> None:
        events = self._events("分析用户反馈", OfflineDemoAgent())
        self.assertEqual([], [e for e in events if e["type"] == "token"])
        self.assertEqual("result", events[-1]["type"])
        self.assertTrue(events[-1]["result"].is_valid)

    def test_empty_requirement_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._events("   ", OfflineDemoAgent())

    def test_validator_only_sees_complete_aggregated_content(self) -> None:
        """Streamed pieces are display-only; the validator gets the full workflow."""
        workflow = offline_demo_workflow("分析用户反馈")
        agent = FakeStreamingAgent([workflow])
        seen = []

        def recording_validate(candidate, *args, **kwargs):
            seen.append(copy.deepcopy(candidate))
            return validate_runtime_workflow(candidate, *args, **kwargs)

        with mock.patch("src.core.pipeline.validate_runtime_workflow", side_effect=recording_validate):
            events = self._events("分析用户反馈", agent)

        token_events = [event for event in events if event["type"] == "token"]
        self.assertGreaterEqual(len(token_events), 2, msg="expected the output to be streamed in pieces")
        self.assertTrue(events[-1]["result"].is_valid)
        self.assertEqual(len(seen), 1, msg="validator must run exactly once per attempt")
        self.assertEqual(seen[0], workflow)

    def test_events_agent_streams_thinking_and_validates_content_only(self) -> None:
        workflow = offline_demo_workflow("分析用户反馈")
        agent = FakeStreamingEventsAgent([(["先理解需求", "再设计节点"], workflow)])
        seen = []

        def recording_validate(candidate, *args, **kwargs):
            seen.append(copy.deepcopy(candidate))
            return validate_runtime_workflow(candidate, *args, **kwargs)

        with mock.patch("src.core.pipeline.validate_runtime_workflow", side_effect=recording_validate):
            events = self._events("分析用户反馈", agent)

        thinking_events = [event for event in events if event["type"] == "thinking"]
        self.assertEqual(
            [event["content"] for event in thinking_events], ["先理解需求", "再设计节点"]
        )
        token_text = "".join(event["content"] for event in events if event["type"] == "token")
        self.assertEqual(token_text, json.dumps(workflow, ensure_ascii=False))
        self.assertNotIn("先理解需求", token_text)
        self.assertTrue(events[-1]["result"].is_valid)
        self.assertEqual(seen, [workflow])


class PromptTest(unittest.TestCase):
    def test_prompt_contains_contract_rules(self) -> None:
        schema_text = (PROJECT_ROOT / "src" / "schemas" / "workflow.schema.json").read_text(
            encoding="utf-8"
        )
        prompt = build_system_prompt(schema_text)
        self.assertIn("Workflow IR JSON", prompt)
        self.assertIn("input_schema", prompt)
        self.assertIn("use version \"0.2.0\"", prompt)
        self.assertIn("condition", prompt)
        self.assertIn("ACTUAL task", prompt)
        self.assertIn("ready-to-use deliverable", prompt)


class ServerHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        # Force offline mode and isolate persisted settings/workflows.
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self._data_tmp = tempfile.TemporaryDirectory()
        os.environ["QWQ_DATA_DIR"] = self._data_tmp.name
        os.environ["QWQ_AUTH_DISABLED"] = "1"
        for key in ("QWQ_LLM_API_KEY", "MOONSHOT_API_KEY", "MOONSHOTAI_CN_API_KEY"):
            os.environ.pop(key, None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QwQHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._env_patch.stop()
        self._data_tmp.cleanup()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_health_reports_offline_demo(self) -> None:
        with urllib.request.urlopen(self._url("/api/health"), timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["mode"], "offline-demo")
        self.assertFalse(payload["llm_configured"])

    def test_client_disconnect_does_not_dump_traceback(self) -> None:
        handler = QwQHandler.__new__(QwQHandler)
        handler.rfile = mock.Mock()
        handler.rfile.readline.side_effect = ConnectionResetError(54, "Connection reset by peer")
        handler.close_connection = False
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            handler.handle_one_request()
        self.assertTrue(handler.close_connection)
        self.assertEqual(stderr_buf.getvalue(), "")

    def test_index_page_served(self) -> None:
        with urllib.request.urlopen(self._url("/"), timeout=5) as response:
            html = response.read().decode("utf-8")
        self.assertIn("今天想自动化什么", html)
        self.assertIn("/app.js", html)

    def test_docx_export_asset_served_and_wired_into_try_page(self) -> None:
        with urllib.request.urlopen(self._url("/docx_export.js"), timeout=5) as response:
            script = response.read().decode("utf-8")
        self.assertIn("QwQDocx", script)
        self.assertIn(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            script,
        )
        with urllib.request.urlopen(self._url("/try"), timeout=5) as response:
            html = response.read().decode("utf-8")
        self.assertIn("/docx_export.js", html)

    def test_generate_endpoint_returns_valid_workflow(self) -> None:
        request = urllib.request.Request(
            self._url("/api/generate"),
            data=json.dumps({"requirement": "分析用户反馈"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["validation"]["is_valid"])
        self.assertEqual(payload["workflow"]["id"], "wf_offline_demo")
        self.assertEqual(payload["attempts"], 1)
        self.assertIn("duration_ms", payload)

    def test_generate_rejects_empty_requirement(self) -> None:
        request = urllib.request.Request(
            self._url("/api/generate"),
            data=json.dumps({"requirement": "  "}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_mascot_and_home_served(self) -> None:
        with urllib.request.urlopen(self._url("/mascot.png"), timeout=5) as response:
            data = response.read()
        self.assertTrue(data.startswith(b"\x89PNG"))
        with urllib.request.urlopen(self._url("/"), timeout=5) as response:
            html = response.read().decode("utf-8")
        self.assertIn("mascot.png", html)
        self.assertIn("今天想自动化什么", html)

    def test_run_endpoint_executes_offline_workflow(self) -> None:
        workflow = offline_demo_workflow("分析用户反馈")
        request = urllib.request.Request(
            self._url("/api/run"),
            data=json.dumps({"workflow": workflow, "inputs": {"requirement": "分析用户反馈"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["execution_mode"], "offline-demo")
        self.assertEqual(payload["context"]["status"], "succeeded")
        self.assertTrue(
            payload["context_validation"]["is_valid"],
            msg=str(payload["context_validation"]),
        )

    def test_generate_stream_endpoint_offline(self) -> None:
        request = urllib.request.Request(
            self._url("/api/generate/stream"),
            data=json.dumps({"requirement": "分析用户反馈"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertIn("text/event-stream", response.headers.get("Content-Type", ""))
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            raw = response.read()

        frames = _sse_frames(raw)
        events = [event for event, _ in frames]
        self.assertIn("status", events)
        self.assertEqual("result", events[-1])
        result = frames[-1][1]
        self.assertTrue(result["ok"])
        self.assertEqual(result["workflow"]["id"], "wf_offline_demo")
        self.assertTrue(result["validation"]["is_valid"])
        self.assertIn("duration_ms", result)

    def test_generate_stream_rejects_empty_requirement(self) -> None:
        request = urllib.request.Request(
            self._url("/api/generate/stream"),
            data=json.dumps({"requirement": "  "}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_generate_stream_emits_error_event_on_llm_failure(self) -> None:
        failing_agent = FakeAgent([LLMRequestError("boom")])
        request = urllib.request.Request(
            self._url("/api/generate/stream"),
            data=json.dumps({"requirement": "分析用户反馈"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch("src.web.server.agent_from_env", return_value=failing_agent):
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertIn("text/event-stream", response.headers.get("Content-Type", ""))
                raw = response.read()

        frames = _sse_frames(raw)
        error_frames = [data for event, data in frames if event == "error"]
        self.assertTrue(error_frames, msg=f"no error frame in {frames}")
        self.assertFalse(error_frames[0]["ok"])
        self.assertIn("boom", error_frames[0]["error"])

    def test_run_endpoint_rejects_invalid_workflow(self) -> None:
        request = urllib.request.Request(
            self._url("/api/run"),
            data=json.dumps({"workflow": {"id": "bad"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_run_stream_endpoint_executes_offline_workflow(self) -> None:
        workflow = offline_demo_workflow("分析用户反馈")
        request = urllib.request.Request(
            self._url("/api/run/stream"),
            data=json.dumps({"workflow": workflow, "inputs": {"requirement": "分析用户反馈"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            self.assertIn("text/event-stream", response.headers.get("Content-Type", ""))
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            raw = response.read()

        frames = _sse_frames(raw)
        events = [event for event, _ in frames]
        self.assertEqual("workflow_started", events[0])
        self.assertIn("node_started", events)
        self.assertIn("node_finished", events)
        self.assertIn("workflow_finished", events)
        self.assertEqual("result", events[-1])
        result = frames[-1][1]
        self.assertTrue(result["ok"])
        self.assertEqual(result["execution_mode"], "offline-demo")
        self.assertEqual(result["context"]["status"], "succeeded")
        self.assertTrue(
            result["context_validation"]["is_valid"],
            msg=str(result["context_validation"]),
        )

    def test_run_stream_rejects_invalid_workflow(self) -> None:
        request = urllib.request.Request(
            self._url("/api/run/stream"),
            data=json.dumps({"workflow": {"id": "bad"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_run_stream_emits_error_event_on_executor_failure(self) -> None:
        workflow = offline_demo_workflow("分析用户反馈")
        request = urllib.request.Request(
            self._url("/api/run/stream"),
            data=json.dumps({"workflow": workflow, "inputs": {}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch("src.web.server.execute_workflow", side_effect=RuntimeError("kaput")):
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertIn("text/event-stream", response.headers.get("Content-Type", ""))
                raw = response.read()

        frames = _sse_frames(raw)
        error_frames = [data for event, data in frames if event == "error"]
        self.assertTrue(error_frames, msg=f"no error frame in {frames}")
        self.assertFalse(error_frames[0]["ok"])
        self.assertIn("kaput", error_frames[0]["error"])

    def test_run_stream_emits_node_token_events_with_streaming_llm(self) -> None:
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

        def fake_stream(messages):
            return iter(['{"out":', ' "ok"}'])

        request = urllib.request.Request(
            self._url("/api/run/stream"),
            data=json.dumps({"workflow": workflow, "inputs": {}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch(
            "src.web.server.llm_stream_callable_from_env", return_value=fake_stream
        ):
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read()

        frames = _sse_frames(raw)
        token_frames = [data for event, data in frames if event == "node_token"]
        self.assertEqual(len(token_frames), 2)
        self.assertEqual("".join(frame["content"] for frame in token_frames), '{"out": "ok"}')
        self.assertEqual({frame["node_id"] for frame in token_frames}, {"n1"})
        self.assertEqual({frame["attempt"] for frame in token_frames}, {1})
        result = frames[-1][1]
        self.assertEqual(frames[-1][0], "result")
        self.assertTrue(result["ok"])
        self.assertEqual(result["context"]["node_results"]["n1"]["outputs"], {"out": "ok"})
        self.assertTrue(result["context_validation"]["is_valid"])

    def test_run_stream_emits_node_thinking_events(self) -> None:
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

        def fake_events(messages):
            return iter(
                [
                    {"type": "thinking", "text": "先想一下"},
                    {"type": "content", "text": '{"out": "ok"}'},
                ]
            )

        request = urllib.request.Request(
            self._url("/api/run/stream"),
            data=json.dumps({"workflow": workflow, "inputs": {}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch(
            "src.web.server.llm_stream_events_callable_from_env", return_value=fake_events
        ):
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read()

        frames = _sse_frames(raw)
        thinking_frames = [data for event, data in frames if event == "node_thinking"]
        self.assertEqual(len(thinking_frames), 1)
        self.assertEqual(thinking_frames[0]["content"], "先想一下")
        self.assertEqual(thinking_frames[0]["node_id"], "n1")
        result = frames[-1][1]
        self.assertEqual(frames[-1][0], "result")
        self.assertTrue(result["ok"])
        self.assertEqual(result["context"]["node_results"]["n1"]["outputs"], {"out": "ok"})
        self.assertTrue(result["context_validation"]["is_valid"])

    def test_unknown_route_returns_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/nope"), timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
