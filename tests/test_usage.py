"""Tests for per-call usage capture and reference cost calculation."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agents.workflow_ir_agent import chat_completion  # noqa: E402
from src.core.usage import (  # noqa: E402
    UsageTracker,
    _cost_for,
    usage_context,
    usage_counts,
    estimate_tokens,
    price_for_model,
)


class FakeResponse:
    def __init__(self, lines, content_type="text/event-stream"):
        self._lines = lines
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def __iter__(self):
        return iter(self._lines)

    def read(self):
        return b"".join(self._lines)


class UsageTests(unittest.TestCase):
    def test_extracts_standard_and_cached_usage(self) -> None:
        counts = usage_counts(
            {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "total_tokens": 1500,
                "prompt_tokens_details": {"cached_tokens": 200},
            }
        )
        self.assertEqual(counts, {"prompt_tokens": 1200, "completion_tokens": 300, "cached_tokens": 200})
        self.assertIsNone(usage_counts(None))

    def test_estimates_tokens_without_provider_usage(self) -> None:
        self.assertGreater(estimate_tokens("你好世界"), 0)
        self.assertGreater(estimate_tokens("hello world"), 0)
        self.assertEqual(estimate_tokens(""), 0)

    def test_cost_uses_peak_and_offpeak_prices(self) -> None:
        peak = datetime(2026, 12, 23, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        offpeak = datetime(2026, 12, 23, 19, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        pricing = price_for_model("deepseek-flash")
        self.assertIsNotNone(pricing)
        self.assertEqual(_cost_for(pricing, 1_000_000, 1_000_000, 0, now=peak), 10.0)
        self.assertEqual(_cost_for(pricing, 1_000_000, 1_000_000, 0, now=offpeak), 5.0)

    def test_tracker_summary_counts_call_and_unknown_price(self) -> None:
        tracker = UsageTracker()
        tracker.record(
            model="deepseek-flash",
            base_url="https://api.deepseek.com/v1",
            messages=[{"role": "user", "content": "用户需求：测试"}],
            content="结果",
            usage={"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        )
        tracker.record(
            model="unknown-model",
            base_url="https://example.test/v1",
            messages=[{"role": "user", "content": "节点：测试"}],
            content="结果",
            usage=None,
        )
        summary = tracker.summary()
        self.assertEqual(summary["calls"], 2)
        self.assertEqual(summary["unknown_price_calls"], 1)
        self.assertTrue(summary["estimated"])
        first = summary["records"][0]
        self.assertEqual(first["label"], "生成工作流")
        self.assertGreater(first["cost"], 0)
        second = summary["records"][1]
        self.assertIsNone(second["cost"])

    def test_streaming_usage_is_recorded(self) -> None:
        lines = [
            b'data: ' + json.dumps({"choices": [{"delta": {"content": "hi"}}]}).encode() + b"\n",
            b'data: ' + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {
                "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15
            }}).encode() + b"\n",
            b"data: [DONE]\n",
        ]
        with usage_context() as tracker:
            with mock.patch("urllib.request.urlopen", return_value=FakeResponse(lines)):
                result = chat_completion(
                    api_key="sk-test",
                    base_url="https://api.deepseek.com/v1",
                    model="deepseek-flash",
                    messages=[{"role": "user", "content": "用户需求：测试"}],
                )
        self.assertEqual(result, "hi")
        summary = tracker.summary()
        self.assertEqual(summary["calls"], 1)
        self.assertFalse(summary["estimated"])
        self.assertEqual(summary["records"][0]["prompt_tokens"], 10)

    def test_non_stream_usage_is_recorded(self) -> None:
        payload = {
            "choices": [{"message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
        }
        with usage_context() as tracker:
            with mock.patch(
                "urllib.request.urlopen",
                return_value=FakeResponse(
                    [json.dumps(payload).encode("utf-8")], content_type="application/json"
                ),
            ):
                result = chat_completion(
                    api_key="sk-test",
                    base_url="https://api.deepseek.com/v1",
                    model="deepseek-flash",
                    messages=[{"role": "user", "content": "hi"}],
                )
        self.assertEqual(result, "hello")
        self.assertEqual(tracker.summary()["records"][0]["completion_tokens"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
