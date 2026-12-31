"""Workflow IR generation agents for the minimal QwQ application.

The production path calls an OpenAI-compatible chat-completions endpoint
(default: Moonshot ``https://api.moonshot.cn/v1``).  ``OfflineDemoAgent``
exists so the page remains runnable without an API key; it is clearly marked
as demo mode in both the API payload and the UI.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from src.core import credentials, net_guard
from src.core.storage import current_user_id, env_settings_allowed, load_saved_settings
from src.core.usage import record_llm_call

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = PROJECT_ROOT / "src" / "schemas" / "workflow.schema.json"

DEFAULT_BASE_URL = "https://api.moonshot.cn/v1"
DEFAULT_MODEL = "kimi-k3"


class LLMConfigurationError(RuntimeError):
    """Raised when an LLM agent is constructed without usable configuration."""


class LLMRequestError(RuntimeError):
    """Raised when the LLM request fails or returns an unusable response."""


class WorkflowParseError(ValueError):
    """Raised when LLM text does not contain a JSON object."""


_RULES = """\
Semantic rules enforced by the Python validator (in addition to the schema):
- nodes: at least one node; ids unique, exact and case-sensitive; type is one of
  llm, tool, condition, transform, validation; name non-empty.
- connections: source and target must reference existing node ids; no
  self-loops; the graph must be a DAG (no cycles); with more than one node the
  whole graph must be weakly connected.
- condition nodes: EVERY outgoing edge of a condition node MUST have a
  non-empty "label"; labels must be unique among that condition's outgoing
  edges. Labels on other node types are optional.
- input_schema / output_schema item names must be unique within their own
  array (workflow level and each node level are independent).
- error_handling.strategy is "fail_fast" or "retry_then_fail"; max_retries is
  an integer >= 0 (default 3).
- use version "0.2.0" (the current contract version).
- No extra fields are allowed at any level; do not emit runtime inputs/outputs.
"""


def build_system_prompt(schema_text: str) -> str:
    return (
        "You are QwQ's Workflow Architect. Convert the user's requirement into a "
        "single QwQ Workflow IR JSON object.\n"
        "Output ONLY the JSON object: no markdown fences, no commentary.\n\n"
        "Authoritative JSON Schema for structure:\n"
        f"{schema_text}\n\n"
        f"{_RULES}\n"
        "Design guidance:\n"
        "- Prefer 4-8 nodes with meaningful Chinese names and short ascii snake_case ids.\n"
        "- Give every node a short Chinese \"comment\" field (a plain note without a "
        "leading // prefix, not executed at runtime) explaining what that module does.\n"
        "- Provide workflow-level input_schema and output_schema. Optionally add "
        "node-level input_schema/output_schema to llm and transform nodes.\n"
        "- Include error_handling with strategy retry_then_fail and max_retries 3 "
        "unless the user asks otherwise.\n"
        "- Give each llm node an input_schema listing the exact upstream field "
        "names it needs; only those fields are sent to the model at runtime. In "
        "templates (transform template / prompt_template), placeholders support "
        "dot paths like {data.title} or {items.0.name}; missing or blank values "
        "fail the node, so reference fields that upstream output_schema declares.\n"
        "- Topic and deliverable fidelity is a hard requirement. The workflow name, "
        "node tasks and final output must all serve THIS user's domain and requested "
        "deliverable. Never substitute a nearby task or a common template. If the user "
        "asks for 教案 / 教学设计 / lesson plan, the final node must generate a complete, "
        "classroom-ready lesson plan (objectives, key/difficult points, teaching process "
        "and other requested sections), NEVER a score analysis, mind map or study plan.\n"
        "- Only create a mind map (思维导图/脑图) when the user explicitly asks for one. "
        "Then the final node's output must use mermaid mindmap syntax in a fenced "
        "```mermaid block so the UI can render it.\n"
        "- The workflow must accomplish the user's ACTUAL task. Node names, prompts "
        "and schemas must be specific to the user's subject matter; never fall back "
        "to generic steps like parse_requirement / execute_task / revise_result "
        "unless that truly is the task.\n"
        "- Each llm node's config.prompt must be a complete standalone instruction "
        "written in Chinese unless the user asks otherwise: name the exact domain and "
        "topic scope, state every required section/step, item count, depth and output "
        "format, and demand the full deliverable rather than an outline or a plan about "
        "what you would write. Do not copy a subject or deliverable from examples or "
        "instructions into a different user request.\n"
        "- The final node must output the ready-to-use deliverable itself (for example "
        "the full lesson plan, article or table), not a summary or description about it.\n\n"
        "Runtime semantics (the generated workflow must be executable):\n"
        "- Nodes run in topological order. Workflow inputs and the outputs of "
        "successful nodes are available as variables to downstream nodes; use "
        "consistent output_schema names so expressions and templates can reference them.\n"
        "- llm node: put the task instruction in config.prompt (or config.prompt_template). "
        "Declare expected result fields in node output_schema; the runtime asks the model "
        "for JSON with exactly those field names. Do not put model or temperature in config.\n"
        "- tool node: set config.tool_name to one of: echo, now, calculator, json_pick, "
        "http_get, mcp. Params: calculator uses config.expression; json_pick uses config.path "
        "(dot path); http_get uses config.url. Use llm nodes for analysis/generation instead "
        "of inventing other tools.\n"
        "- mcp gateway tool node: keep config.tool_name = \"mcp\" (never put the external tool "
        "name in tool_name), set config.mcp_server to a configured server name (default "
        "\"local_tools\"), config.mcp_tool to the external tool name (for local_tools: "
        "text_stats(text), fetch_web_text(url, max_chars)), and config.arguments to a JSON "
        "object whose string values may use {var} or {a.b} templates. For JSON-returning MCP "
        "tools declare node output_schema [{\"name\": \"result\"}] so downstream nodes can "
        "reference {result.chars} etc. Short example (fetch web text for an llm summary node): "
        "{\"tool_name\": \"mcp\", \"mcp_server\": \"local_tools\", \"mcp_tool\": "
        "\"fetch_web_text\", \"arguments\": {\"url\": \"{page_url}\", \"max_chars\": 4000}} "
        "with node output_schema [{\"name\": \"result\"}] (workflow input_schema declares "
        "page_url), wired into an llm node that summarizes the fetched content.\n"
        "- transform node: set config.template with {variable} or {{variable}} placeholders "
        "filled from available variables.\n"
        "- condition node: set config.expression to a simple boolean expression over available "
        "variables (for example confidence < 0.8 or len(items) > 0); avoid complex "
        "comprehensions and method calls. Set config.true_label and config.false_label to the "
        "exact labels of its two outgoing edges (for example pass / fail).\n"
        "- validation node: set config.expression; the run fails if it is not true.\n"
    )


def _ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("QWQ_LLM_CAFILE")
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    try:
        import certifi  # type: ignore
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def extract_json_object(text: str) -> dict[str, Any]:
    """Return the first JSON object found in ``text``.

    Accepts raw JSON, fenced JSON, and JSON surrounded by short prose.  Raises
    :class:`WorkflowParseError` when no JSON object can be decoded.
    """

    if not isinstance(text, str) or not text.strip():
        raise WorkflowParseError("agent output is empty")

    candidates: list[str] = [match.group(1).strip() for match in _FENCE_RE.finditer(text)]
    candidates.append(text.strip())

    decoder = json.JSONDecoder()
    for candidate in candidates:
        for start in (i for i, ch in enumerate(candidate) if ch == "{"):
            try:
                value, _ = decoder.raw_decode(candidate[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value

    snippet = " ".join(text.split())[:160]
    raise WorkflowParseError(f"no JSON object found in agent output: {snippet!r}")


_STREAM_DONE = object()


def normalize_base_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL.

    Accepts URLs that already include ``/chat/completions`` (common when
    copying an endpoint from a provider console) and strips that suffix so the
    final path is not duplicated. Trailing slashes are removed.
    """

    value = str(base_url or "").strip().rstrip("/")
    suffix = "/chat/completions"
    if value.endswith(suffix):
        value = value[: -len(suffix)].rstrip("/")
    return value


def _error_text(payload: Any) -> str | None:
    """Extract a human-readable provider error from a decoded JSON payload."""
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            for key in ("message", "type", "code", "detail"):
                value = err.get(key)
                if value:
                    return str(value)
            return json.dumps(err, ensure_ascii=False)[:400]
        if isinstance(err, str) and err.strip():
            return err.strip()
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        message = payload.get("message")
        if isinstance(message, str) and message.strip() and "error" in payload:
            return message.strip()
    return None


def _extract_error_message(detail: str) -> str:
    text = str(detail or "").strip()
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return text[:500]
    message = _error_text(payload)
    return message[:500] if message else text[:500]


def _format_http_error(status: int, detail: str, *, model: str = "") -> str:
    message = _extract_error_message(detail)
    hints: list[str] = []
    if status == 401:
        hints.append("API Key 与当前 Base URL/服务商不匹配或已失效，请在 API 设置中检查")
    elif status == 403:
        hints.append("没有权限访问该接口或模型，请检查账户权限与 API 设置")
    elif status == 404:
        hints.append("接口或模型不存在，请检查 Base URL 与模型 ID")
    elif status == 400 and model and "model" in message.lower():
        hints.append("模型 ID 可能不属于当前服务商，请从模型下拉列表选择")
    suffix = f"（{'；'.join(hints)}）" if hints else ""
    return f"LLM HTTP {status}: {message}{suffix}"


def _iter_sse_data(response) -> Any:
    """Yield decoded SSE ``data:`` payloads, then the ``_STREAM_DONE`` sentinel.

    Comment lines (``: keep-alive``) and non-data fields are ignored. Provider
    error payloads (``{"error": ...}`` or ``event: error``) are converted into
    :class:`LLMRequestError` so the UI shows the real reason instead of an
    empty-content error.
    """

    event_type: str | None = None
    for raw_line in response:
        line = raw_line.strip()
        if not line or line.startswith(b":"):
            continue
        if line.startswith(b"event:"):
            event_type = line[len(b"event:"):].strip().decode("utf-8", "replace").lower()
            continue
        if not line.startswith(b"data:"):
            continue
        data = line[len(b"data:"):].strip()
        if data == b"[DONE]":
            yield _STREAM_DONE
            return
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMRequestError(
                f"malformed SSE event from LLM: {data[:200]!r}"
            ) from exc
        error_message = _error_text(payload)
        if error_message:
            raise LLMRequestError(f"LLM stream error: {error_message}")
        if event_type == "error":
            message = None
            if isinstance(payload, dict):
                message = payload.get("message") or payload.get("detail")
            raise LLMRequestError(
                f"LLM stream error: "
                f"{message or json.dumps(payload, ensure_ascii=False)[:400]}"
            )
        event_type = None
        yield payload


def _build_chat_request(
    *,
    api_key: str,
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    temperature: float | None,
    stream: bool = True,
    max_tokens_field: str = "max_tokens",
    include_usage: bool = True,
) -> urllib.request.Request:
    if not api_key or not api_key.strip():
        raise LLMConfigurationError("LLM API key is empty")
    request_body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": stream,
    }
    request_body[max_tokens_field] = max_tokens
    if temperature is not None:
        request_body["temperature"] = temperature
    if stream and include_usage:
        request_body["stream_options"] = {"include_usage": True}
    body = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(
        f"{normalize_base_url(base_url)}/chat/completions",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
        },
    )


def _profile_key(profile: dict[str, Any]) -> tuple:
    return (
        bool(profile.get("stream", True)),
        profile.get("max_tokens_field", "max_tokens"),
        profile.get("temperature") is not None,
        bool(profile.get("include_usage", True)),
    )


def _fallback_profile(
    profile: dict[str, Any],
    status: int,
    detail: str,
    *,
    model: str,
) -> dict[str, Any] | None:
    """Return a parameter-adjusted request profile for known provider quirks.

    Different OpenAI-compatible providers reject a few standard parameters:

    - newer OpenAI reasoning models require ``max_completion_tokens`` instead of
      ``max_tokens``;
    - some models only accept the default temperature;
    - some gateways do not support ``stream: true``.

    We react only to specific 400/404/405/422 responses, never to auth errors.
    """

    if status not in (400, 404, 405, 422):
        return None
    text = str(detail or "").lower()
    lowered_model = str(model or "").lower()

    if profile.get("max_tokens_field", "max_tokens") == "max_tokens":
        mentions_completion_tokens = "max_completion_tokens" in text
        mentions_max_tokens = "max_tokens" in text and any(
            token in text
            for token in ("not supported", "unsupported", "unknown", "invalid", "unrecognized")
        )
        known_reasoning_model = bool(re.match(r"(o[134]|gpt-5)", lowered_model)) and (
            "max_tokens" in text or "parameter" in text
        )
        if mentions_completion_tokens or mentions_max_tokens or known_reasoning_model:
            next_profile = dict(profile)
            next_profile["max_tokens_field"] = "max_completion_tokens"
            return next_profile

    if profile.get("temperature") is not None and "temperature" in text and any(
        token in text
        for token in ("unsupported", "not supported", "only", "invalid", "must be")
    ):
        next_profile = dict(profile)
        next_profile["temperature"] = None
        return next_profile

    if profile.get("include_usage", True) and any(
        token in text for token in ("stream_options", "include_usage")
    ):
        next_profile = dict(profile)
        next_profile["include_usage"] = False
        return next_profile

    if profile.get("stream", True) and "stream" in text and any(
        token in text
        for token in (
            "not supported",
            "unsupported",
            "does not support",
            "must be false",
            "streaming is not",
        )
    ):
        next_profile = dict(profile)
        next_profile["stream"] = False
        next_profile["include_usage"] = False
        return next_profile

    return None


def _response_content_type(response) -> str:
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    try:
        return str(headers.get("Content-Type", "") or "").lower()
    except Exception:
        return ""


def _content_from_non_stream_payload(payload: Any) -> str:
    error_message = _error_text(payload)
    if error_message:
        raise LLMRequestError(f"LLM stream error: {error_message}")
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            for container_key in ("message", "delta"):
                container = choice.get(container_key)
                if isinstance(container, dict):
                    content = container.get("content")
                    if isinstance(content, str):
                        return content
                    if isinstance(content, list):
                        pieces = []
                        for part in content:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                pieces.append(part["text"])
                            elif isinstance(part, str):
                                pieces.append(part)
                        return "".join(pieces)
    for key in ("output_text", "text", "content"):
        if isinstance(payload.get(key), str):
            return payload[key]
    return ""


def _read_non_stream_response(response) -> str:
    raw = response.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        preview = raw[:300].decode("utf-8", "replace")
        raise LLMRequestError(f"LLM returned an invalid JSON response: {preview!r}") from exc
    return _content_from_non_stream_payload(payload)


def _reasoning_from_container(container: Any) -> str:
    """Extract reasoning/thinking text from a delta or message object."""
    if not isinstance(container, dict):
        return ""
    for key in ("reasoning_content", "reasoning"):
        value = container.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _reasoning_from_non_stream_payload(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            for container_key in ("message", "delta"):
                thinking = _reasoning_from_container(choice.get(container_key))
                if thinking:
                    return thinking
    return ""


def _read_non_stream_events(response) -> tuple[str, str, Any]:
    """Return (content, reasoning, usage) from a non-streaming JSON response."""
    raw = response.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        preview = raw[:300].decode("utf-8", "replace")
        raise LLMRequestError(f"LLM returned an invalid JSON response: {preview!r}") from exc
    return (
        _content_from_non_stream_payload(payload),
        _reasoning_from_non_stream_payload(payload),
        payload.get("usage") if isinstance(payload, dict) else None,
    )


def _open_llm_request(request: urllib.request.Request, *, timeout: float, context):
    """Open an LLM HTTP request, enforcing public-network safety for members.

    Member requests always get public-URL validation, redirect validation and
    (when no proxy applies) connection pinning to the checked DNS answer.
    Owner/local requests keep direct access to local model servers (Ollama).
    """
    if not net_guard.public_only():
        return urllib.request.urlopen(request, timeout=timeout, context=context)
    net_guard.validate_public_url(request.full_url, https_only=True)
    opener = net_guard.public_opener_for(request.full_url, context=context, https_only=True)
    return opener.open(request, timeout=timeout)


def iter_chat_completion_events(
    *,
    api_key: str,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    messages: list[dict[str, str]],
    timeout: float = 600.0,
    read_timeout: float = 60.0,
    max_tokens: int = 8192,
    temperature: float | None = None,
    ssl_context: ssl.SSLContext | None = None,
):
    """Yield ``{"type": "thinking"|"content", "text": str}`` pieces over SSE.

    Same transport, retry and error semantics as :func:`iter_chat_completion`,
    but reasoning-capable models (``delta.reasoning_content``) also produce
    ``thinking`` pieces.  Thinking is display-only: the empty-content check
    and every consumer that parses the output must use ``content`` pieces only.
    """

    profile: dict[str, Any] = {
        "stream": True,
        "max_tokens_field": "max_tokens",
        "temperature": temperature,
        "include_usage": True,
    }
    visited = {_profile_key(profile)}
    context = ssl_context or _ssl_context()

    while True:
        request = _build_chat_request(
            api_key=api_key,
            base_url=base_url,
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=profile["temperature"],
            stream=profile["stream"],
            max_tokens_field=profile["max_tokens_field"],
            include_usage=profile.get("include_usage", True),
        )
        try:
            response = _open_llm_request(request, timeout=read_timeout, context=context)
        except net_guard.URLSafetyError as exc:
            raise LLMRequestError(f"LLM request blocked: {exc}") from exc
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:1200].decode("utf-8", "replace")
            next_profile = _fallback_profile(profile, exc.code, detail, model=model)
            if next_profile is not None:
                key = _profile_key(next_profile)
                if key not in visited:
                    visited.add(key)
                    profile = next_profile
                    continue
            raise LLMRequestError(
                _format_http_error(exc.code, detail, model=model)
            ) from exc
        except urllib.error.URLError as exc:
            raise LLMRequestError(f"LLM request failed: {exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            raise LLMRequestError(f"LLM request failed: {exc}") from exc
        break

    started = time.monotonic()
    parts: list[str] = []
    finish_reason: str | None = None
    saw_done = False
    usage_payload: Any = None

    with response:
        content_type = _response_content_type(response)
        if not profile["stream"] or "application/json" in content_type:
            content, thinking, usage_payload = _read_non_stream_events(response)
            record_llm_call(
                model=model,
                base_url=base_url,
                messages=messages,
                content=content,
                usage=usage_payload,
            )
            if thinking:
                yield {"type": "thinking", "text": thinking}
            if content:
                yield {"type": "content", "text": content}
                return
            raise LLMRequestError("LLM returned empty content")

        for event in _iter_sse_data(response):
            if event is _STREAM_DONE:
                saw_done = True
                break
            if time.monotonic() - started > timeout:
                raise LLMRequestError(
                    f"LLM stream exceeded overall timeout of {timeout}s"
                )
            if not isinstance(event, dict):
                continue
            if event.get("usage"):
                usage_payload = event.get("usage")
            choices = event.get("choices")
            if not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            thinking = _reasoning_from_container(delta)
            piece = delta.get("content") if isinstance(delta, dict) else None
            message = choice.get("message")
            if isinstance(message, dict):
                if not thinking:
                    thinking = _reasoning_from_container(message)
                if not piece:
                    piece = message.get("content")
            if thinking:
                yield {"type": "thinking", "text": thinking}
            if isinstance(piece, list):
                piece = "".join(
                    str(part.get("text", "")) if isinstance(part, dict) else str(part)
                    for part in piece
                )
            if piece:
                parts.append(piece)
                yield {"type": "content", "text": piece}
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

    record_llm_call(
        model=model,
        base_url=base_url,
        messages=messages,
        content="".join(parts),
        usage=usage_payload,
    )
    if not saw_done and finish_reason is None:
        raise LLMRequestError(
            "LLM stream ended without a [DONE] event "
            f"(received {sum(len(part) for part in parts)} characters)"
        )
    if not "".join(parts).strip():
        raise LLMRequestError(
            f"LLM returned empty content (finish_reason={finish_reason!r})"
        )


def iter_chat_completion(
    *,
    api_key: str,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    messages: list[dict[str, str]],
    timeout: float = 600.0,
    read_timeout: float = 60.0,
    max_tokens: int = 8192,
    temperature: float | None = None,
    ssl_context: ssl.SSLContext | None = None,
):
    """Yield assistant content pieces as they arrive over SSE.

    ``read_timeout`` is the per-socket-read (idle) timeout; ``timeout`` is an
    overall deadline for the whole stream.  A few provider-specific parameter
    incompatibilities trigger one automatic retry with an adjusted request
    (``max_completion_tokens``, omitted temperature, or non-streaming mode).
    Raises ``LLMRequestError`` on transport failure, malformed events, an
    overall timeout, or a stream that ends without content/completion.

    Reasoning pieces are filtered out; use :func:`iter_chat_completion_events`
    to receive them as ``thinking`` pieces for live display.
    """

    for event in iter_chat_completion_events(
        api_key=api_key,
        base_url=base_url,
        model=model,
        messages=messages,
        timeout=timeout,
        read_timeout=read_timeout,
        max_tokens=max_tokens,
        temperature=temperature,
        ssl_context=ssl_context,
    ):
        if event["type"] == "content":
            yield event["text"]


def chat_completion(
    *,
    api_key: str,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    messages: list[dict[str, str]],
    timeout: float = 600.0,
    read_timeout: float = 60.0,
    max_tokens: int = 8192,
    temperature: float | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> str:
    """Call an OpenAI-compatible ``/chat/completions`` endpoint and return text.

    Uses ``iter_chat_completion`` (SSE streaming) internally and returns the
    aggregated content.
    """

    return "".join(
        iter_chat_completion(
            api_key=api_key,
            base_url=base_url,
            model=model,
            messages=messages,
            timeout=timeout,
            read_timeout=read_timeout,
            max_tokens=max_tokens,
            temperature=temperature,
            ssl_context=ssl_context,
        )
    ).strip()


class LLMWorkflowAgent:
    """Generate Workflow IR through an OpenAI-compatible chat API."""

    mode = "llm"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = 600.0,
        read_timeout: float = 60.0,
        max_tokens: int = 8192,
        temperature: float | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise LLMConfigurationError("LLM API key is empty")
        self.api_key = api_key.strip()
        self.base_url = normalize_base_url(base_url)
        self.model = model
        self.timeout = timeout
        self.read_timeout = read_timeout
        self.max_tokens = max_tokens
        self.temperature = temperature
        self._ssl_context = _ssl_context()
        self._system_prompt = build_system_prompt(SCHEMA_PATH.read_text(encoding="utf-8"))

    def _messages(self, requirement: str, feedback: str | None) -> list[dict[str, str]]:
        user = (
            f"用户需求：\n{requirement}\n\n"
            "这是本轮唯一任务目标：工作流名称、节点任务与最终交付物必须直接对应它，"
            "不得替换成相近但不同的产物（例如把教案做成思维导图）。\n"
            "请只输出一个 Workflow IR JSON 对象，不要输出解释或 Markdown。"
        )
        if feedback:
            user += (
                "\n\n上一次输出未通过校验，请逐条修正后重新输出完整 JSON"
                "（仍然只输出 JSON）：\n" + feedback
            )
        return [
            {"role": "system", "content": self._system_prompt},
            {"role": "user", "content": user},
        ]

    def generate(self, requirement: str, feedback: str | None = None) -> dict[str, Any]:
        content = chat_completion(
            api_key=self.api_key,
            base_url=self.base_url,
            model=self.model,
            messages=self._messages(requirement, feedback),
            timeout=self.timeout,
            read_timeout=self.read_timeout,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            ssl_context=self._ssl_context,
        )
        return extract_json_object(content)

    def generate_stream(self, requirement: str, feedback: str | None = None):
        """Yield assistant content pieces while generating Workflow IR."""

        yield from iter_chat_completion(
            api_key=self.api_key,
            base_url=self.base_url,
            model=self.model,
            messages=self._messages(requirement, feedback),
            timeout=self.timeout,
            read_timeout=self.read_timeout,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            ssl_context=self._ssl_context,
        )

    def generate_stream_events(self, requirement: str, feedback: str | None = None):
        """Yield thinking/content pieces while generating Workflow IR."""

        yield from iter_chat_completion_events(
            api_key=self.api_key,
            base_url=self.base_url,
            model=self.model,
            messages=self._messages(requirement, feedback),
            timeout=self.timeout,
            read_timeout=self.read_timeout,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            ssl_context=self._ssl_context,
        )


class OfflineDemoAgent:
    """Deterministic valid workflow used when no LLM API key is configured."""

    mode = "offline-demo"

    def generate(self, requirement: str, feedback: str | None = None) -> dict[str, Any]:
        return offline_demo_workflow(requirement)


def offline_demo_workflow(requirement: str) -> dict[str, Any]:
    brief = " ".join(requirement.split()) or "未指定需求"
    title = brief[:20]
    return {
        "id": "wf_offline_demo",
        "name": f"离线示例：{title}",
        "version": "0.2.0",
        "description": f"离线演示工作流（未配置 LLM API Key）。需求：{brief[:200]}",
        "input_schema": [
            {
                "name": "requirement",
                "type": "string",
                "required": True,
                "description": "用户需求原文",
            }
        ],
        "output_schema": [
            {"name": "result", "type": "string", "description": "最终结果"}
        ],
        "error_handling": {"strategy": "retry_then_fail", "max_retries": 3},
        "nodes": [
            {
                "id": "parse_requirement",
                "type": "llm",
                "name": "需求解析",
                "config": {"prompt": "解析用户需求，提炼任务目标、约束与预期产出，形成任务摘要。"},
                "input_schema": [
                    {"name": "requirement", "type": "string", "required": True}
                ],
                "output_schema": [{"name": "task_brief", "type": "string"}],
            },
            {
                "id": "execute_task",
                "type": "tool",
                "name": "执行任务",
                "config": {"tool_name": "echo"},
                "input_schema": [{"name": "task_brief", "type": "string"}],
                "output_schema": [{"name": "raw_result", "type": "string"}],
            },
            {
                "id": "quality_check",
                "type": "condition",
                "name": "结果质量检查",
                "config": {
                    "expression": "len(str(raw_result)) > 0",
                    "true_label": "pass",
                    "false_label": "fail",
                },
                "input_schema": [{"name": "raw_result", "type": "string"}],
                "output_schema": [{"name": "passed", "type": "boolean"}],
            },
            {
                "id": "revise_result",
                "type": "llm",
                "name": "修订完善",
                "config": {"prompt": "根据原始结果与用户需求进行修订完善，输出修订后的结果。"},
                "input_schema": [{"name": "raw_result", "type": "string"}],
                "output_schema": [{"name": "revised_result", "type": "string"}],
            },
            {
                "id": "format_output",
                "type": "transform",
                "name": "整理输出",
                "config": {"template": "{{raw_result}}"},
                "input_schema": [{"name": "result_text", "type": "string"}],
                "output_schema": [{"name": "result", "type": "string"}],
            },
        ],
        "connections": [
            {"source": "parse_requirement", "target": "execute_task"},
            {"source": "execute_task", "target": "quality_check"},
            {"source": "quality_check", "target": "format_output", "label": "pass"},
            {"source": "quality_check", "target": "revise_result", "label": "fail"},
            {"source": "revise_result", "target": "format_output"},
        ],
    }




def _pick_setting(saved: dict[str, Any], key: str, env_name: str) -> Any:
    value = saved.get(key)
    if value is not None and (not isinstance(value, str) or value.strip()):
        return value
    if not env_settings_allowed():
        return None
    value = os.environ.get(env_name)
    if value is not None and str(value).strip():
        return value
    return None


def _coerce_float(value: Any, default: float | None) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: Any, default: int) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _env_llm_key() -> str:
    return (
        os.environ.get("QWQ_LLM_API_KEY")
        or os.environ.get("MOONSHOT_API_KEY")
        or os.environ.get("MOONSHOTAI_CN_API_KEY")
        or ""
    ).strip()


def _resolve_llm_settings(*, include_secret: bool = True) -> dict[str, Any]:
    saved = load_saved_settings()
    credential_id = str(saved.get("credential_id") or "").strip()
    user_id = current_user_id()
    auth_scoped = user_id is not None and not env_settings_allowed()
    api_key = ""
    if include_secret:
        if auth_scoped:
            if credential_id:
                # Decrypt only here, for the duration of this request's agent.
                api_key = credentials.get_credential_secret(user_id, credential_id) or ""
        else:
            # Legacy local single-user mode (QWQ_AUTH_DISABLED=1) and CLI use.
            api_key = str(saved.get("api_key") or "").strip()
            if not api_key and env_settings_allowed():
                api_key = _env_llm_key()
    base_url = normalize_base_url(
        str(_pick_setting(saved, "base_url", "QWQ_LLM_BASE_URL") or DEFAULT_BASE_URL)
    )
    if include_secret and auth_scoped and net_guard.public_only():
        try:
            net_guard.validate_public_url(base_url, https_only=True)
        except net_guard.URLSafetyError as exc:
            raise LLMRequestError(
                "当前账号的模型地址不被允许（成员账号仅支持公网 HTTPS）：" + str(exc)
            ) from exc
    model = str(_pick_setting(saved, "model", "QWQ_LLM_MODEL") or DEFAULT_MODEL).strip()
    timeout = _coerce_float(
        _pick_setting(saved, "timeout", "QWQ_LLM_TIMEOUT"), 600.0
    ) or 600.0
    read_timeout = _coerce_float(
        _pick_setting(saved, "read_timeout", "QWQ_LLM_READ_TIMEOUT"), 60.0
    ) or 60.0
    max_tokens = _coerce_int(
        _pick_setting(saved, "max_tokens", "QWQ_LLM_MAX_TOKENS"), 8192
    )
    temperature_raw = _pick_setting(saved, "temperature", "QWQ_LLM_TEMPERATURE")
    return {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "timeout": timeout,
        "read_timeout": read_timeout,
        "max_tokens": max_tokens,
        "temperature": _coerce_float(temperature_raw, None),
    }


def llm_env_settings() -> dict[str, Any] | None:
    """Return effective chat settings (saved local config first, then env)."""
    settings = _resolve_llm_settings()
    return settings if settings["api_key"] else None


def public_llm_settings() -> dict[str, Any]:
    """Effective settings without ever decrypting or returning the secret key."""
    saved = load_saved_settings()
    settings = _resolve_llm_settings(include_secret=False)
    settings.pop("api_key", None)
    user_id = current_user_id()
    auth_scoped = user_id is not None and not env_settings_allowed()
    credential_id = str(saved.get("credential_id") or "").strip()
    credential_meta = None
    hint = ""
    if auth_scoped:
        # Only metadata is read here; ciphertext stays encrypted in SQLite.
        if credential_id:
            credential_meta = credentials.get_credential_metadata(user_id, credential_id)
        configured = credential_meta is not None
        hint = credential_meta["key_hint"] if credential_meta else ""
    else:
        local_key = str(saved.get("api_key") or "").strip()
        if not local_key and env_settings_allowed():
            local_key = _env_llm_key()
        configured = bool(local_key)
        if local_key:
            hint = local_key[:3] + "…" + local_key[-4:] if len(local_key) > 10 else "已配置"
    settings["api_key_configured"] = configured
    settings["api_key_hint"] = hint
    settings["credential_id"] = credential_id or None
    settings["credential"] = credential_meta
    return settings


def llm_callable_from_env():
    """Return a ``chat(messages) -> str`` callable, or None when not configured."""
    settings = llm_env_settings()
    if settings is None:
        return None
    cached_ssl = _ssl_context()

    def call(messages: list[dict[str, str]]) -> str:
        return chat_completion(messages=messages, ssl_context=cached_ssl, **settings)

    return call


def llm_stream_callable_from_env():
    """Return a ``chat(messages) -> iterator[str]`` callable, or None.

    The returned callable streams assistant content pieces via SSE.  It is
    used only for live progress display; callers must still aggregate the
    pieces before parsing or validating the content.
    """
    settings = llm_env_settings()
    if settings is None:
        return None
    cached_ssl = _ssl_context()

    def call(messages: list[dict[str, str]]):
        return iter_chat_completion(messages=messages, ssl_context=cached_ssl, **settings)

    return call


def llm_stream_events_callable_from_env():
    """Return a ``chat(messages) -> iterator[dict]`` callable, or None.

    Each yielded event is ``{"type": "thinking"|"content", "text": str}``.
    Thinking pieces are display-only; callers must aggregate and parse only
    the content pieces.
    """
    settings = llm_env_settings()
    if settings is None:
        return None
    cached_ssl = _ssl_context()

    def call(messages: list[dict[str, str]]):
        return iter_chat_completion_events(
            messages=messages, ssl_context=cached_ssl, **settings
        )

    return call


def offline_chat_completion(messages: list[dict[str, str]]) -> str:
    """Deterministic stand-in for LLM node calls in offline demo mode."""
    user = ""
    for message in reversed(messages):
        if message.get("role") == "user":
            user = message.get("content", "")
            break
    if "字段为：" in user:
        spec = user.split("字段为：", 1)[1].split("。", 1)[0]
        names = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", spec)
        if names:
            return json.dumps({name: "（离线演示结果）" for name in names}, ensure_ascii=False)
    return "（离线演示结果）已根据输入完成节点任务。"


def _probe_chat_endpoint(
    *, api_key: str, base_url: str, model: str, timeout: float
) -> dict[str, Any]:
    """Validate credentials with a tiny non-streaming chat request.

    Used as a fallback when a provider does not expose ``GET /models``.
    """
    if not model:
        return {
            "ok": False,
            "message": "该服务未提供 /models，且尚未选择模型，无法测试连接",
            "models": [],
        }
    profile: dict[str, Any] = {
        "stream": False,
        "max_tokens_field": "max_tokens",
        "temperature": None,
    }
    visited = {_profile_key(profile)}
    while True:
        request = _build_chat_request(
            api_key=api_key,
            base_url=base_url,
            model=model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=8,
            temperature=None,
            stream=False,
            max_tokens_field=profile["max_tokens_field"],
        )
        try:
            with _open_llm_request(
                request,
                timeout=min(max(float(timeout or 20.0), 1.0), 30.0),
                context=_ssl_context(),
            ) as response:
                raw = response.read()
        except net_guard.URLSafetyError as exc:
            return {"ok": False, "message": str(exc), "models": []}
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:600].decode("utf-8", "replace")
            next_profile = _fallback_profile(profile, exc.code, detail, model=model)
            if next_profile is not None:
                key = _profile_key(next_profile)
                if key not in visited:
                    visited.add(key)
                    profile = next_profile
                    continue
            return {
                "ok": False,
                "message": _format_http_error(exc.code, detail, model=model),
                "models": [],
            }
        except urllib.error.URLError as exc:
            return {"ok": False, "message": f"连接失败：{exc.reason}", "models": []}
        except (TimeoutError, OSError) as exc:
            return {"ok": False, "message": f"连接失败：{exc}", "models": []}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"ok": True, "message": "连接成功（已通过 chat 接口验证）", "models": []}
        error_message = _error_text(payload)
        if error_message:
            return {"ok": False, "message": f"LLM error: {error_message}", "models": []}
        return {
            "ok": True,
            "message": "连接成功（该服务不提供 /models，已通过 chat 接口验证）",
            "models": [],
        }


def probe_api_connection(
    *,
    api_key: str,
    base_url: str,
    timeout: float = 20.0,
    model: str = "",
) -> dict[str, Any]:
    """Probe ``GET <base_url>/models`` and return ok/message/models."""
    if not api_key or not api_key.strip():
        return {"ok": False, "message": "API Key 为空", "models": []}
    url = f"{normalize_base_url(base_url)}/models"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Accept": "application/json",
        },
    )
    try:
        with _open_llm_request(
            request,
            timeout=min(max(float(timeout or 20.0), 1.0), 30.0),
            context=_ssl_context(),
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except net_guard.URLSafetyError as exc:
        return {"ok": False, "message": str(exc), "models": []}
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:600].decode("utf-8", "replace")
        if exc.code in (404, 405):
            return _probe_chat_endpoint(
                api_key=api_key,
                base_url=base_url,
                model=model,
                timeout=timeout,
            )
        return {
            "ok": False,
            "message": _format_http_error(exc.code, detail, model=model),
            "models": [],
        }
    except urllib.error.URLError as exc:
        return {"ok": False, "message": f"连接失败：{exc.reason}", "models": []}
    except (TimeoutError, OSError, ValueError) as exc:
        return {"ok": False, "message": f"连接失败：{exc}", "models": []}

    models: list[str] = []
    seen: set[str] = set()
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            for item in data:
                model_id = item.get("id") if isinstance(item, dict) else item
                if isinstance(model_id, str) and model_id and model_id not in seen:
                    seen.add(model_id)
                    models.append(model_id)
    message = f"连接成功（发现 {len(models)} 个模型）" if models else "连接成功"
    return {"ok": True, "message": message, "models": models}


def check_api_connection(
    *, api_key: str, base_url: str, timeout: float = 20.0
) -> tuple[bool, str]:
    """Backward-compatible tuple wrapper around :func:`probe_api_connection`."""
    result = probe_api_connection(api_key=api_key, base_url=base_url, timeout=timeout)
    return bool(result["ok"]), str(result["message"])


def agent_from_env() -> "LLMWorkflowAgent | OfflineDemoAgent":
    """Build the agent from saved local settings, falling back to env vars.

    Accepted API key variables (first non-empty wins):
    ``QWQ_LLM_API_KEY``, ``MOONSHOT_API_KEY``, ``MOONSHOTAI_CN_API_KEY``.
    """
    settings = llm_env_settings()
    if settings is None:
        return OfflineDemoAgent()
    return LLMWorkflowAgent(**settings)
