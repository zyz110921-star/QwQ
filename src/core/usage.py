"""Per-request AI usage tracking and reference pricing.

The tracker is deliberately small and provider-agnostic.  A context variable
collects every chat-completion call made while handling one generation/run
request.  Providers that return ``usage`` in their response get exact token
counts; otherwise we fall back to a clearly-marked character-based estimate.

Money is a *reference* estimate from built-in public list prices (CNY/USD per
million tokens), not a bill.  The UI labels it accordingly.
"""

from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from src.core.model_catalog import PROVIDERS

PRICING_NOTE = "费用按内置参考价估算，实际以服务商账单为准"
PRICING_AS_OF = "2026-12"

# Peak prices for the DeepSeek models; off-peak is half of these values.
MODEL_PRICING: dict[str, dict[str, Any]] = {
    "deepseek-flash": {
        "currency": "CNY",
        "input": 2.0,
        "output": 8.0,
        "cache_input": 0.04,
        "peak_half": True,
    },
    "deepseek-v4-pro": {
        "currency": "CNY",
        "input": 9.0,
        "output": 27.0,
        "cache_input": 0.30,
        "peak_half": True,
    },
    "kimi-k3.1-pro": {
        "currency": "CNY",
        "input": 13.0,
        "output": 68.0,
        "cache_input": 1.30,
    },
    "kimi-k3.1-pro-highspeed": {
        "currency": "CNY",
        "input": 26.0,
        "output": 136.0,
        "cache_input": 1.30,
    },
    "kimi-k3": {
        "currency": "CNY",
        "input": 20.0,
        "output": 100.0,
        "cache_input": 2.00,
    },
    "gpt-5.4": {
        "currency": "USD",
        "input": 2.50,
        "output": 15.00,
        "cache_input": 0.25,
    },
    "glm-5.4": {
        "currency": "USD",
        "input": 1.40,
        "output": 4.40,
        "cache_input": 0.26,
    },
}

_current_tracker: contextvars.ContextVar["UsageTracker | None"] = contextvars.ContextVar(
    "qwq_usage_tracker", default=None
)


def _normalize_url(url: str) -> str:
    value = str(url or "").strip().rstrip("/")
    if value.endswith("/chat/completions"):
        value = value[: -len("/chat/completions")].rstrip("/")
    return value


def provider_for_base_url(base_url: str) -> str:
    target = _normalize_url(base_url).lower()
    for provider in PROVIDERS:
        base = _normalize_url(provider.get("base_url", "")).lower()
        if base and (target == base or target.startswith(base + "/")):
            return str(provider.get("id", ""))
    return ""


def _is_deepseek_peak(now: datetime | None = None) -> bool:
    """DeepSeek peak: weekdays 09-12 and 14-18 Beijing time (holidays ignored)."""
    moment = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    if moment.weekday() >= 5:
        return False
    minutes = moment.hour * 60 + moment.minute
    return (9 * 60 <= minutes < 12 * 60) or (14 * 60 <= minutes < 18 * 60)


def price_for_model(model: str, provider_id: str = "") -> dict[str, Any] | None:
    if provider_id == "ollama":
        return {
            "currency": "CNY",
            "input": 0.0,
            "output": 0.0,
            "cache_input": 0.0,
            "free": True,
        }
    entry = MODEL_PRICING.get(str(model or "").strip())
    return dict(entry) if entry else None


def estimate_tokens(text: str) -> int:
    """Rough fallback when a provider does not return usage."""
    if not text:
        return 0
    cjk = 0
    for char in text:
        code = ord(char)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF
        ):
            cjk += 1
    other = len(text) - cjk
    return max(1, int(round(cjk + other / 4.0)))


def _as_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def usage_counts(usage: Any) -> dict[str, int] | None:
    """Extract OpenAI-compatible usage from a provider payload."""
    if not isinstance(usage, dict):
        return None
    prompt = _as_int(
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or usage.get("prompt_tokens_total")
    )
    completion = _as_int(
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or usage.get("completion_tokens_total")
    )
    total = _as_int(usage.get("total_tokens"))
    if prompt is None and total is not None and completion is not None:
        prompt = max(0, total - completion)
    if completion is None and total is not None and prompt is not None:
        completion = max(0, total - prompt)
    if prompt is None and completion is None and total is None:
        return None
    prompt = prompt or 0
    completion = completion or 0
    cached = _as_int(usage.get("prompt_cache_hit_tokens"))
    if cached is None:
        cached = _as_int(usage.get("cache_read_input_tokens"))
    if cached is None:
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
        if isinstance(details, dict):
            cached = _as_int(details.get("cached_tokens"))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": min(cached or 0, prompt),
    }


def _label_for_messages(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages or []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = str(message.get("content", "")).strip()
        if not text:
            break
        first_line = text.splitlines()[0].strip()
        if first_line.startswith("节点：") or first_line.startswith("节点:"):
            name = first_line.split("：", 1)[-1].split(":", 1)[-1].strip()
            return "节点：" + (name[:20] or "未命名")
        if "用户需求：" in text:
            return "生成工作流"
        break
    return "AI 调用"


def _cost_for(
    pricing: dict[str, Any],
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int,
    *,
    now: datetime | None = None,
) -> float:
    if pricing.get("free"):
        return 0.0
    input_price = float(pricing.get("input", 0.0))
    cache_price = float(pricing.get("cache_input", input_price))
    output_price = float(pricing.get("output", 0.0))
    if pricing.get("peak_half") and not _is_deepseek_peak(now):
        input_price *= 0.5
        cache_price *= 0.5
        output_price *= 0.5
    cached = min(max(cached_tokens, 0), prompt_tokens)
    normal = max(prompt_tokens - cached, 0)
    return round(
        (
            normal * input_price
            + cached * cache_price
            + completion_tokens * output_price
        )
        / 1_000_000.0,
        8,
    )


class UsageTracker:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(
        self,
        *,
        model: str,
        base_url: str,
        messages: list[dict[str, Any]],
        content: str,
        usage: Any = None,
    ) -> None:
        prompt_text = "\n".join(
            str(message.get("content", ""))
            for message in (messages or [])
            if isinstance(message, dict)
        )
        input_chars = sum(
            len(str(message.get("content", "")))
            for message in (messages or [])
            if isinstance(message, dict)
        )
        output_chars = len(content or "")
        counts = usage_counts(usage)
        estimated = counts is None
        if counts is None:
            counts = {
                "prompt_tokens": estimate_tokens(prompt_text),
                "completion_tokens": estimate_tokens(content or ""),
                "cached_tokens": 0,
            }
        elif not counts["prompt_tokens"] and not counts["completion_tokens"]:
            estimated = True
            counts["prompt_tokens"] = estimate_tokens(prompt_text)
            counts["completion_tokens"] = estimate_tokens(content or "")
        provider_id = provider_for_base_url(base_url)
        pricing = price_for_model(model, provider_id)
        cost = None
        currency = None
        free = False
        if pricing:
            currency = pricing.get("currency")
            free = bool(pricing.get("free"))
            cost = _cost_for(
                pricing,
                counts["prompt_tokens"],
                counts["completion_tokens"],
                counts["cached_tokens"],
            )
        record = {
            "index": len(self.records) + 1,
            "label": _label_for_messages(messages or []),
            "model": str(model or ""),
            "provider": provider_id,
            "input_chars": input_chars,
            "output_chars": output_chars,
            "prompt_tokens": counts["prompt_tokens"],
            "completion_tokens": counts["completion_tokens"],
            "cached_tokens": counts["cached_tokens"],
            "cost": cost,
            "currency": currency,
            "free": free,
            "estimated": estimated,
        }
        with self._lock:
            record["index"] = len(self.records) + 1
            self.records.append(record)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            records = [dict(item) for item in self.records]
        cost_by_currency: dict[str, float] = {}
        unknown_price_calls = 0
        free_calls = 0
        estimated = False
        for record in records:
            estimated = estimated or bool(record.get("estimated"))
            if record.get("free"):
                free_calls += 1
            if record.get("cost") is None or not record.get("currency"):
                unknown_price_calls += 1
                continue
            currency = str(record["currency"])
            cost_by_currency[currency] = round(
                cost_by_currency.get(currency, 0.0) + float(record["cost"]), 8
            )
        currency = next(iter(cost_by_currency)) if len(cost_by_currency) == 1 else None
        cost_total = cost_by_currency.get(currency) if currency else None
        return {
            "calls": len(records),
            "records": records,
            "input_chars": sum(int(item.get("input_chars", 0)) for item in records),
            "output_chars": sum(int(item.get("output_chars", 0)) for item in records),
            "cost_total": cost_total,
            "currency": currency,
            "cost_by_currency": cost_by_currency,
            "unknown_price_calls": unknown_price_calls,
            "free_calls": free_calls,
            "estimated": estimated,
            "pricing_note": PRICING_NOTE,
            "pricing_as_of": PRICING_AS_OF,
        }


def current_tracker() -> UsageTracker | None:
    return _current_tracker.get()


def record_llm_call(
    *,
    model: str,
    base_url: str,
    messages: list[dict[str, Any]],
    content: str,
    usage: Any = None,
) -> None:
    tracker = current_tracker()
    if tracker is not None:
        tracker.record(
            model=model,
            base_url=base_url,
            messages=messages,
            content=content,
            usage=usage,
        )


@contextmanager
def usage_context():
    tracker = UsageTracker()
    token = _current_tracker.set(tracker)
    try:
        yield tracker
    finally:
        _current_tracker.reset(token)
