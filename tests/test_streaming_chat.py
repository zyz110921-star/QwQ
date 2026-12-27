"""Unit tests for the streaming (SSE) chat completion client.

These tests never call a real LLM.  ``urllib.request.urlopen`` is patched to
return a fake byte-stream response so SSE parsing is tested deterministically.
"""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import (  # noqa: E402
    LLMRequestError,
    chat_completion,
    iter_chat_completion,
    iter_chat_completion_events,
    probe_api_connection,
)


def _event(content=None, finish_reason=None) -> bytes:
    delta: dict = {}
    if content is not None:
        delta["content"] = content
    choice: dict = {"delta": delta}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return b"data: " + json.dumps({"choices": [choice]}).encode("utf-8") + b"\n"


def _thinking_event(text, finish_reason=None) -> bytes:
    choice: dict = {"delta": {"reasoning_content": text}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return b"data: " + json.dumps({"choices": [choice]}).encode("utf-8") + b"\n"


class FakeStreamResponse:
    """Context-manager byte-line stream standing in for an HTTP response."""

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def __iter__(self):
        return iter(self._lines)


def run_chat(lines, **overrides):
    kwargs = {
        "api_key": "test-key",
        "base_url": "https://example.test/v1",
        "model": "test-model",
        "messages": [{"role": "user", "content": "hi"}],
    }
    kwargs.update(overrides)
    with mock.patch(
        "urllib.request.urlopen", return_value=FakeStreamResponse(lines)
    ) as patched:
        result = chat_completion(**kwargs)
    return result, patched


def run_chat_iter(lines, **overrides):
    kwargs = {
        "api_key": "test-key",
        "base_url": "https://example.test/v1",
        "model": "test-model",
        "messages": [{"role": "user", "content": "hi"}],
    }
    kwargs.update(overrides)
    with mock.patch(
        "urllib.request.urlopen", return_value=FakeStreamResponse(lines)
    ) as patched:
        pieces = list(iter_chat_completion(**kwargs))
    return pieces, patched


class ChatCompletionStreamTest(unittest.TestCase):
    def test_aggregates_delta_content_across_events(self) -> None:
        lines = [
            _event("Hello, "),
            _event("world", finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        result, _ = run_chat(lines)
        self.assertEqual("Hello, world", result)

    def test_aggregates_utf8_content(self) -> None:
        lines = [
            _event('{"id": "wf_demo", '),
            _event('"name": "你好世界"}', finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        result, _ = run_chat(lines)
        self.assertEqual('{"id": "wf_demo", "name": "你好世界"}', result)

    def test_ignores_keepalive_comments_blank_and_event_lines(self) -> None:
        lines = [
            b": keep-alive\n",
            b"\n",
            b"event: message\n",
            _event("ok", finish_reason="stop"),
            b": keep-alive\n",
            b"data: [DONE]\n",
        ]
        result, _ = run_chat(lines)
        self.assertEqual("ok", result)

    def test_request_enables_streaming_and_sse_accept_header(self) -> None:
        lines = [_event("ok", finish_reason="stop"), b"data: [DONE]\n"]
        _, patched = run_chat(lines)
        request = patched.call_args.args[0]
        body = json.loads(request.data.decode("utf-8"))
        self.assertTrue(body["stream"])
        self.assertEqual(request.headers.get("Accept"), "text/event-stream")

    def test_missing_done_raises(self) -> None:
        lines = [_event("partial content")]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat(lines)
        self.assertIn("[DONE]", str(ctx.exception))
        self.assertIn("15 characters", str(ctx.exception))

    def test_empty_content_raises_with_finish_reason(self) -> None:
        lines = [_event(finish_reason="length"), b"data: [DONE]\n"]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat(lines)
        self.assertIn("finish_reason='length'", str(ctx.exception))

    def test_malformed_event_raises(self) -> None:
        lines = [b"data: {not json}\n"]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat(lines)
        self.assertIn("malformed SSE event", str(ctx.exception))

    def test_overall_timeout_guard(self) -> None:
        lines = [_event("ok", finish_reason="stop"), b"data: [DONE]\n"]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat(lines, timeout=0.0)
        self.assertIn("overall timeout", str(ctx.exception))

    def test_read_timeout_is_passed_to_urlopen(self) -> None:
        lines = [_event("ok", finish_reason="stop"), b"data: [DONE]\n"]
        _, patched = run_chat(lines, read_timeout=42.0)
        self.assertEqual(patched.call_args.kwargs["timeout"], 42.0)


class IterChatCompletionTest(unittest.TestCase):
    def test_yields_pieces_incrementally(self) -> None:
        lines = [
            _event("Hello, "),
            _event("world", finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        pieces, _ = run_chat_iter(lines)
        self.assertEqual(["Hello, ", "world"], pieces)

    def test_skips_empty_deltas_and_non_dict_events(self) -> None:
        lines = [
            _event(),
            b"data: {}\n",
            _event("ok", finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        pieces, _ = run_chat_iter(lines)
        self.assertEqual(["ok"], pieces)

    def test_missing_done_raises_after_partial_pieces(self) -> None:
        lines = [_event("partial")]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat_iter(lines)
        self.assertIn("[DONE]", str(ctx.exception))

    def test_malformed_event_raises_mid_iteration(self) -> None:
        lines = [_event("first"), b"data: {bad}\n"]
        with self.assertRaises(LLMRequestError):
            run_chat_iter(lines)

    def test_empty_content_raises(self) -> None:
        lines = [_event(finish_reason="stop"), b"data: [DONE]\n"]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat_iter(lines)
        self.assertIn("empty content", str(ctx.exception))

    def test_chat_completion_aggregates_iter_output(self) -> None:
        lines = [
            _event("  padded "),
            _event("content  ", finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        result, _ = run_chat(lines)
        self.assertEqual("padded content", result)


class IterChatCompletionEventsTest(unittest.TestCase):
    def run_events(self, lines, **overrides):
        kwargs = {
            "api_key": "test-key",
            "base_url": "https://example.test/v1",
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
        }
        kwargs.update(overrides)
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeStreamResponse(lines)
        ):
            return list(iter_chat_completion_events(**kwargs))

    def test_thinking_and_content_arrive_in_order(self) -> None:
        lines = [
            _thinking_event("先分析需求，"),
            _thinking_event("再拆解步骤。"),
            _event('{"id": '),
            _event('"wf"}', finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        events = self.run_events(lines)
        self.assertEqual(
            events,
            [
                {"type": "thinking", "text": "先分析需求，"},
                {"type": "thinking", "text": "再拆解步骤。"},
                {"type": "content", "text": '{"id": '},
                {"type": "content", "text": '"wf"}'},
            ],
        )

    def test_iter_chat_completion_filters_thinking(self) -> None:
        lines = [
            _thinking_event("只有思考"),
            _event('{"id": "wf"}', finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        pieces, _ = run_chat_iter(lines)
        self.assertEqual(['{"id": "wf"}'], pieces)

    def test_thinking_only_stream_still_counts_as_empty_content(self) -> None:
        lines = [
            _thinking_event("想了很多但没输出"),
            _event(finish_reason="stop"),
            b"data: [DONE]\n",
        ]
        with self.assertRaises(LLMRequestError) as ctx:
            self.run_events(lines)
        self.assertIn("empty content", str(ctx.exception))

    def test_non_stream_payload_carries_reasoning(self) -> None:
        payload = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "reasoning_content": "非流式推理",
                        "content": '{"id": "wf"}',
                    },
                    "finish_reason": "stop",
                }
            ]
        }
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeJsonResponse(payload)
        ):
            events = list(
                iter_chat_completion_events(
                    api_key="test-key",
                    base_url="https://example.test/v1",
                    model="test-model",
                    messages=[{"role": "user", "content": "hi"}],
                )
            )
        self.assertEqual(
            events,
            [
                {"type": "thinking", "text": "非流式推理"},
                {"type": "content", "text": '{"id": "wf"}'},
            ],
        )

    def test_probe_connection_returns_models(self) -> None:
        payload = {"data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}]}
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeJsonResponse(payload)
        ) as patched:
            result = probe_api_connection(
                api_key="test-key",
                base_url="https://example.test/v1/chat/completions",
                timeout=5,
                model="model-a",
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["model-b", "model-a"])
        request = patched.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/models")

    def test_probe_connection_401_has_helpful_message(self) -> None:
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=make_http_error(401, "Invalid Authentication"),
        ):
            result = probe_api_connection(
                api_key="test-key", base_url="https://example.test/v1", model="test-model"
            )
        self.assertFalse(result["ok"])
        self.assertIn("Invalid Authentication", result["message"])
        self.assertIn("Base URL", result["message"])

    def test_probe_falls_back_to_chat_when_models_endpoint_missing(self) -> None:
        payload = {"choices": [{"message": {"content": "pong"}}]}
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[
                make_http_error(404, "not found"),
                FakeJsonResponse(payload),
            ],
        ) as patched:
            result = probe_api_connection(
                api_key="test-key",
                base_url="https://example.test/v1",
                timeout=5,
                model="test-model",
            )
        self.assertTrue(result["ok"])
        self.assertIn("chat", result["message"])
        self.assertEqual(len(patched.call_args_list), 2)
        chat_request = patched.call_args_list[1].args[0]
        self.assertEqual(chat_request.full_url, "https://example.test/v1/chat/completions")


if __name__ == "__main__":
    unittest.main(verbosity=2)

class FakeJsonResponse:
    """Context-manager non-streaming JSON response for fallback tests."""

    def __init__(self, payload, content_type="application/json"):
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self._body


def make_http_error(status, message):
    body = json.dumps(
        {"error": {"message": message, "type": "invalid_request_error"}}
    ).encode("utf-8")
    return urllib.error.HTTPError(
        "https://example.test/v1/chat/completions",
        status,
        "error",
        {},
        io.BytesIO(body),
    )


class ProviderCompatibilityTest(unittest.TestCase):
    def _kwargs(self, **overrides):
        kwargs = {
            "api_key": "test-key",
            "base_url": "https://example.test/v1",
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
        }
        kwargs.update(overrides)
        return kwargs

    def test_finish_reason_without_done_is_accepted(self) -> None:
        result, _ = run_chat([_event("done", finish_reason="stop")])
        self.assertEqual(result, "done")

    def test_normalizes_base_url_including_endpoint_suffix(self) -> None:
        _, patched = run_chat(
            [_event("ok", finish_reason="stop"), b"data: [DONE]\n"],
            base_url="https://example.test/v1/chat/completions/",
        )
        request = patched.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")

    def test_sse_error_payload_raises_with_provider_message(self) -> None:
        lines = [
            b'data: {"error": {"message": "Invalid Authentication", '
            b'"type": "invalid_authentication_error"}}\n'
        ]
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat(lines)
        self.assertIn("Invalid Authentication", str(ctx.exception))

    def test_event_error_raises_with_message(self) -> None:
        lines = [b"event: error\n", b'data: {"message": "quota exceeded"}\n']
        with self.assertRaises(LLMRequestError) as ctx:
            run_chat(lines)
        self.assertIn("quota exceeded", str(ctx.exception))

    def test_non_sse_json_response_is_accepted(self) -> None:
        payload = {
            "choices": [
                {"message": {"role": "assistant", "content": "JSON fallback works"}}
            ]
        }
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeJsonResponse(payload)
        ):
            result = chat_completion(**self._kwargs())
        self.assertEqual(result, "JSON fallback works")

    def test_falls_back_to_max_completion_tokens(self) -> None:
        error = make_http_error(
            400,
            "Unsupported parameter: 'max_tokens' is not supported with this model. "
            "Use 'max_completion_tokens' instead.",
        )
        stream = FakeStreamResponse(
            [_event("ok", finish_reason="stop"), b"data: [DONE]\n"]
        )
        with mock.patch(
            "urllib.request.urlopen", side_effect=[error, stream]
        ) as patched:
            result = chat_completion(**self._kwargs())
        self.assertEqual(result, "ok")
        first = json.loads(patched.call_args_list[0].args[0].data.decode("utf-8"))
        second = json.loads(patched.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertIn("max_tokens", first)
        self.assertIn("max_completion_tokens", second)
        self.assertNotIn("max_tokens", second)

    def test_falls_back_when_temperature_is_unsupported(self) -> None:
        error = make_http_error(
            400,
            "Unsupported value: 'temperature' does not support 0.7 with this model. "
            "Only the default (1) value is supported.",
        )
        stream = FakeStreamResponse(
            [_event("ok", finish_reason="stop"), b"data: [DONE]\n"]
        )
        with mock.patch(
            "urllib.request.urlopen", side_effect=[error, stream]
        ) as patched:
            result = chat_completion(**self._kwargs(temperature=0.7))
        self.assertEqual(result, "ok")
        second = json.loads(patched.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertNotIn("temperature", second)

    def test_falls_back_to_non_streaming_when_stream_unsupported(self) -> None:
        error = make_http_error(400, "stream is not supported by this model")
        payload = {"choices": [{"message": {"content": "non-stream fallback"}}]}
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[error, FakeJsonResponse(payload)],
        ) as patched:
            result = chat_completion(**self._kwargs())
        self.assertEqual(result, "non-stream fallback")
        second = json.loads(patched.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertFalse(second["stream"])

    def test_401_error_includes_provider_hint(self) -> None:
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=make_http_error(401, "Invalid Authentication"),
        ):
            with self.assertRaises(LLMRequestError) as ctx:
                chat_completion(**self._kwargs())
        message = str(ctx.exception)
        self.assertIn("Invalid Authentication", message)
        self.assertIn("Base URL", message)
