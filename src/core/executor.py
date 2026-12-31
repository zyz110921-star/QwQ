"""Deterministic Workflow IR execution engine for the minimal QwQ app.

The Workflow IR contract intentionally leaves node config semantics free-form
(see ``docs/WORKFLOW_IR_GUIDE.md``).  This module defines the minimal runtime
conventions used by the app:

- Nodes run in topological order; the IR has already been validated as a DAG.
- A variable pool starts with the workflow inputs.  When a node succeeds its
  outputs are merged into the pool; each node receives a snapshot of the pool
  as its runtime ``inputs``.
- ``llm`` nodes call ``llm_fn(messages) -> str``.  The instruction is
  ``config.prompt`` (or ``prompt_template``).  If the node declares
  ``output_schema``, the model is asked for JSON with exactly those names;
  plain-text replies fall back to the first declared output.
- ``tool`` nodes use ``config.tool_name`` from a small registry:
  ``echo``, ``now``, ``calculator``, ``json_pick``, ``http_get``.
- ``transform`` nodes render ``config.template`` with ``{path}`` / ``{{path}}``
  placeholders (dot paths and list indices like ``{items.0.title}`` supported);
  a missing path, ``null`` or blank string raises ``NodeExecutionError``.
  ``prompt_template`` on ``llm`` nodes and ``http_get`` ``url`` use the same rule.
- ``condition`` nodes evaluate a safe boolean expression in
  ``config.expression``.  ``true_label`` / ``false_label`` select the outgoing
  edge; without them truthy/falsy label names are matched, then the first /
  second outgoing edge is used as a deterministic fallback.
- ``validation`` nodes fail the run when ``config.expression`` is not true.
- Error handling follows the workflow contract: ``fail_fast`` makes one
  attempt; ``retry_then_fail`` retries retryable errors up to ``max_retries``
  (default 3).  A node that finally fails stops the workflow.

The returned dict conforms to
``src/schemas/execution_context.schema.json``.
"""

from __future__ import annotations

import ast
import json
import operator
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from src.agents.workflow_ir_agent import LLMRequestError
from src.core import net_guard
from src.core import mcp_client
from src.validators.workflow_validator import validate_workflow

LLMFn = Callable[[list[dict[str, str]]], str]
LLMStreamFn = Callable[[list[dict[str, str]]], Any]
LLMEventsFn = Callable[[list[dict[str, str]]], Any]


class NodeExecutionError(Exception):
    """Raised when one node cannot produce its outputs."""

    def __init__(self, message: str, *, code: str = "NODE_EXECUTION_ERROR", retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class SafeExprError(ValueError):
    """Raised when a condition/validation expression is unusable."""


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {
            key if isinstance(key, str) else str(key): _json_safe(item)
            for key, item in value.items()
        }
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


# ---------------------------------------------------------------------------
# Safe expression evaluator (condition / validation / calculator)
# ---------------------------------------------------------------------------

_SAFE_CALLS: dict[str, Callable[..., Any]] = {
    "len": len,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "sum": sum,
    "any": any,
    "all": all,
}

_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_CMP_OPS: dict[type, Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}

_JSON_WORD_NAMES = {"true": True, "false": False, "null": None}


def evaluate_expression(expression: str, variables: dict[str, Any]) -> Any:
    """Evaluate a restricted Python-like expression against ``variables``."""

    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise SafeExprError(f"invalid expression syntax: {exc.msg}") from exc
    return _eval_expr(tree.body, variables)


def _eval_expr(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, str, bool, type(None))):
            return node.value
        raise SafeExprError("unsupported constant type")

    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id in _JSON_WORD_NAMES:
            return _JSON_WORD_NAMES[node.id]
        raise SafeExprError(f"unknown variable {node.id!r}")

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            value: Any = True
            for operand in node.values:
                value = _eval_expr(operand, env)
                if not value:
                    return value
            return value
        if isinstance(node.op, ast.Or):
            value = False
            for operand in node.values:
                value = _eval_expr(operand, env)
                if value:
                    return value
            return value
        raise SafeExprError("unsupported boolean operator")

    if isinstance(node, ast.UnaryOp):
        operand = _eval_expr(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.USub):
            return -operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        raise SafeExprError("unsupported unary operator")

    if isinstance(node, ast.BinOp):
        fn = _BIN_OPS.get(type(node.op))
        if fn is None:
            raise SafeExprError("unsupported binary operator")
        left = _eval_expr(node.left, env)
        right = _eval_expr(node.right, env)
        try:
            return fn(left, right)
        except Exception as exc:
            raise SafeExprError(f"binary operation failed: {exc}") from exc

    if isinstance(node, ast.Compare):
        left = _eval_expr(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_expr(comparator, env)
            fn = _CMP_OPS.get(type(op))
            if fn is None:
                raise SafeExprError("unsupported comparison operator")
            try:
                ok = fn(left, right)
            except Exception as exc:
                raise SafeExprError(f"comparison failed: {exc}") from exc
            if not ok:
                return False
            left = right
        return True

    if isinstance(node, ast.IfExp):
        return _eval_expr(node.body, env) if _eval_expr(node.test, env) else _eval_expr(node.orelse, env)

    if isinstance(node, ast.Subscript):
        value = _eval_expr(node.value, env)
        if isinstance(node.slice, ast.Slice):
            raise SafeExprError("slices are not supported")
        index = _eval_expr(node.slice, env)
        try:
            return value[index]
        except Exception as exc:
            raise SafeExprError(f"subscript failed: {exc}") from exc

    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise SafeExprError("private attribute access is not allowed")
        value = _eval_expr(node.value, env)
        if isinstance(value, dict) and node.attr in value:
            return value[node.attr]
        raise SafeExprError(f"attribute access is only supported on dict keys: {node.attr!r}")

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_CALLS:
            raise SafeExprError("only safe function calls are allowed")
        if node.keywords:
            raise SafeExprError("keyword arguments are not allowed")
        args = [_eval_expr(arg, env) for arg in node.args]
        try:
            return _SAFE_CALLS[node.func.id](*args)
        except Exception as exc:
            raise SafeExprError(f"function {node.func.id} failed: {exc}") from exc

    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        items = [_eval_expr(elt, env) for elt in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(items)
        if isinstance(node, ast.Set):
            return set(items)
        return items

    if isinstance(node, ast.Dict):
        result: dict[Any, Any] = {}
        for key_node, value_node in zip(node.keys, node.values):
            if key_node is None:
                raise SafeExprError("dict unpacking is not supported")
            result[_eval_expr(key_node, env)] = _eval_expr(value_node, env)
        return result

    if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
        values: list[Any] = []
        _eval_comprehension(node, node.generators, dict(env), values)
        return iter(values) if isinstance(node, ast.GeneratorExp) else values

    raise SafeExprError(f"unsupported expression element: {type(node).__name__}")


def _eval_comprehension(
    node: ast.ListComp | ast.GeneratorExp,
    generators: list[ast.comprehension],
    env: dict[str, Any],
    results: list[Any],
) -> None:
    if not generators:
        results.append(_eval_expr(node.elt, env))
        return
    gen = generators[0]
    if gen.is_async:
        raise SafeExprError("async comprehensions are not supported")
    iterable = _eval_expr(gen.iter, env)
    try:
        items = list(iterable)
    except TypeError as exc:
        raise SafeExprError(f"comprehension source is not iterable: {exc}") from exc
    for item in items:
        new_env = dict(env)
        _assign_comprehension_target(gen.target, item, new_env)
        if all(_eval_expr(cond, new_env) for cond in gen.ifs):
            _eval_comprehension(node, generators[1:], new_env, results)


def _assign_comprehension_target(target: ast.AST, value: Any, env: dict[str, Any]) -> None:
    if isinstance(target, ast.Name):
        if target.id.startswith("_"):
            raise SafeExprError("private comprehension variables are not allowed")
        env[target.id] = value
        return
    if isinstance(target, (ast.Tuple, ast.List)):
        values = list(value)
        if len(values) != len(target.elts):
            raise SafeExprError("comprehension unpacking mismatch")
        for sub_target, sub_value in zip(target.elts, values):
            _assign_comprehension_target(sub_target, sub_value, env)
        return
    raise SafeExprError("unsupported comprehension target")


# ---------------------------------------------------------------------------
# Node runtime helpers
# ---------------------------------------------------------------------------

_PATH_SEGMENT = r"(?:[A-Za-z_][A-Za-z0-9_]*|\d+)"
_PATH_PATTERN = rf"[A-Za-z_][A-Za-z0-9_]*(?:\.{_PATH_SEGMENT})*"
_TEMPLATE_PATH_RE = re.compile(
    rf"\{{\{{\s*({_PATH_PATTERN})\s*\}}\}}|\{{\s*({_PATH_PATTERN})\s*\}}"
)

LLM_CONTEXT_CHAR_LIMIT = 8000


def extract_template_paths(template: str) -> list[str]:
    if not isinstance(template, str):
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for match in _TEMPLATE_PATH_RE.finditer(template):
        path = match.group(1) or match.group(2)
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def _lookup_path(variables: dict[str, Any], path: str) -> Any:
    current: Any = variables
    for segment in path.split("."):
        if isinstance(current, dict):
            if segment not in current:
                raise KeyError(path)
            current = current[segment]
        elif isinstance(current, list) and segment.isdigit():
            index = int(segment)
            if index >= len(current):
                raise KeyError(path)
            current = current[index]
        else:
            raise KeyError(path)
    return current


def render_template(template: str, variables: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        path = match.group(1) or match.group(2)
        try:
            value = _lookup_path(variables, path)
        except KeyError:
            roots = ", ".join(list(variables.keys())[:15]) or "（无可用变量）"
            raise NodeExecutionError(
                f"模板变量路径 {path!r} 在上游数据中不存在（当前可用顶层变量：{roots}）。"
                "请检查模板占位符拼写或调整上游连线/输出字段。",
                code="TEMPLATE_PATH_NOT_FOUND",
                retryable=False,
            ) from None
        if value is None or (isinstance(value, str) and not value.strip()):
            raise NodeExecutionError(
                f"模板变量路径 {path!r} 的值为空（null 或空白字符串），已阻止继续运行以免下游产出空泛结果。"
                "请确认上游节点已产出有效内容，或修改模板引用。",
                code="TEMPLATE_VALUE_EMPTY",
                retryable=False,
            )
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    return _TEMPLATE_PATH_RE.sub(replace, template)


def _shape_outputs(node: dict[str, Any], raw: Any) -> dict[str, Any]:
    specs = [
        item
        for item in (node.get("output_schema") or [])
        if isinstance(item, dict) and item.get("name")
    ]
    declared = [item.get("name") for item in specs]
    data = raw if isinstance(raw, dict) else {"text": raw}
    if not declared:
        return dict(data)
    text_value = data.get("text", data.get("result", data.get("value")))
    outputs: dict[str, Any] = {}
    for index, name in enumerate(declared):
        if name in data:
            outputs[name] = data[name]
        elif text_value is not None and index == 0:
            outputs[name] = text_value
            if specs[index].get("type") in ("number", "integer"):
                for numeric_key in ("value", "result"):
                    candidate = data.get(numeric_key)
                    if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                        outputs[name] = candidate
                        break
        else:
            outputs[name] = None
    return outputs


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _select_llm_inputs(node: dict[str, Any], scope: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    raw_schema = node.get("input_schema")
    fields = [
        item
        for item in (raw_schema if isinstance(raw_schema, list) else [])
        if isinstance(item, dict) and _non_empty_str(item.get("name"))
    ]
    if not fields:
        return dict(scope), False

    selected: dict[str, Any] = {}
    missing_required: list[str] = []
    for item in fields:
        name = str(item["name"]).strip()
        present = name in scope
        value = scope.get(name)
        if item.get("required") and (not present or value is None):
            missing_required.append(name)
        elif present:
            selected[name] = value
    if missing_required:
        raise NodeExecutionError(
            f"LLM 节点「{node.get('name', node['id'])}」缺少必填输入字段："
            + "、".join(repr(n) for n in missing_required)
            + "（已在 input_schema 声明为 required，但上游未提供或为 null）。",
            code="MISSING_REQUIRED_INPUT",
            retryable=False,
        )
    return selected, True


def _fit_prefix(items: Any, limit_check: Callable[[Any], bool], high: int) -> int:
    lo, hi = 0, high
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if limit_check(items[:mid]):
            lo = mid
        else:
            hi = mid - 1
    return lo


def _limited_context_json(data: dict[str, Any], limit: int = LLM_CONTEXT_CHAR_LIMIT) -> str:
    if len(_dumps(data)) <= limit:
        return _dumps(data)

    kept: dict[str, Any] = {}
    notes: list[str] = []
    for key, value in data.items():
        if len(_dumps({**kept, key: value})) <= limit:
            kept[key] = value
            continue
        if isinstance(value, list) and value:
            count = _fit_prefix(value, lambda items: len(_dumps({**kept, key: items})) <= limit, len(value))
            if count > 0:
                kept[key] = value[:count]
                notes.append(f"字段 {key!r} 为数组，仅保留前 {count}/{len(value)} 项（省略 {len(value) - count} 项）")
            else:
                notes.append(f"字段 {key!r} 为数组共 {len(value)} 项，因超长已整体省略")
        elif isinstance(value, str) and value:
            marker = "…[已截断]"
            def fits_string(prefix: str) -> bool:
                return len(_dumps({**kept, key: prefix + marker})) <= limit

            count = _fit_prefix(value, fits_string, len(value) - 1)
            if count > 0:
                kept[key] = value[:count] + marker
                notes.append(f"字段 {key!r} 字符串已截断（原始 {len(value)} 字符，仅保留前 {count} 字符）")
            else:
                notes.append(f"字段 {key!r} 字符串因超长已整体省略（原始 {len(value)} 字符）")
        else:
            notes.append(f"字段 {key!r} 因超长已整体省略（约 {len(_dumps(value))} 字符）")

    notice = (
        f"\n\n[数据截断提示：上游数据总量超过 {limit} 字符上限，以上 JSON 是截断后的不完整数据。"
        + "；".join(notes)
        + "。请勿编造或假设未提供的字段内容。]"
    )
    return _dumps(kept) + notice


def _build_llm_messages(node: dict[str, Any], scope: dict[str, Any], config: dict[str, Any]) -> list[dict[str, str]]:
    if _non_empty_str(config.get("prompt")):
        instruction = config["prompt"]
    elif _non_empty_str(config.get("prompt_template")):
        instruction = render_template(config["prompt_template"], scope)
    else:
        instruction = (
            config.get("prompt")
            or config.get("instruction")
            or config.get("task")
            or node.get("name")
            or "完成该节点任务。"
        )
    selected, filtered = _select_llm_inputs(node, scope)
    system_prompt = config.get("system_prompt") or (
        "You are executing one node of a QwQ workflow. "
        "Follow the node instruction precisely and use the provided data."
    )
    data_label = "可用数据（JSON，仅包含本节点 input_schema 声明的字段）：" if filtered else "可用数据（JSON）："
    parts = [
        f"节点：{node.get('name', node['id'])}",
        f"任务说明：{instruction}",
        data_label,
        _limited_context_json(selected),
    ]
    output_schema = node.get("output_schema") or []
    if output_schema:
        spec = ", ".join(
            f"{item.get('name')}({item.get('type', 'string')})"
            for item in output_schema
            if isinstance(item, dict) and item.get("name")
        )
        parts.append(
            f"请只输出一个 JSON 对象，字段为：{spec}。"
            "不要输出 Markdown 代码块或额外说明文字。每个字段值直接写对应内容，"
            "字符串字段中不要再包一层 JSON 对象或 JSON 字符串，所有字段都必须完整且非空。"
        )
    else:
        parts.append("请直接输出该节点的结果文本，保持简洁清晰。")
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def _has_output_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip()) and value.strip().lower() not in ("null", "none")
    return True


def _decode_json_value(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    # 部分模型会在 JSON 字符串值中直接写入换行或制表符。
    # strict=False 只放宽这类控制字符，正常的 \n 与 \uXXXX 仍由标准解码器还原。
    try:
        return json.loads(stripped, strict=False)
    except (TypeError, ValueError):
        pass
    decoder = json.JSONDecoder(strict=False)
    for index, ch in enumerate(stripped):
        if ch not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(stripped[index:])
        except ValueError:
            continue
        if isinstance(value, (dict, list)):
            return value
    return None


def _collect_llm_dicts(content: str) -> list[dict[str, Any]]:
    queue: list[Any] = []
    candidates = [content]
    candidates.extend(
        match.group(1).strip()
        for match in re.finditer(r"```(?:json|JSON)?\s*([\s\S]*?)```", content)
    )
    for candidate in candidates:
        decoded = _decode_json_value(candidate)
        if decoded is not None:
            queue.append(decoded)
    found: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    while queue and len(found) < 200:
        item = queue.pop(0)
        if isinstance(item, str):
            stripped = item.strip()
            if stripped.startswith(("{", "[")):
                decoded = _decode_json_value(stripped)
                if decoded is not None and decoded is not item:
                    queue.append(decoded)
            continue
        if isinstance(item, list):
            queue.extend(item)
            continue
        if not isinstance(item, dict):
            continue
        marker = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)[:5000]
        if marker not in seen_keys:
            seen_keys.add(marker)
            found.append(item)
        queue.extend(value for value in item.values() if isinstance(value, (dict, list)))
        queue.extend(
            value
            for value in item.values()
            if isinstance(value, str) and value.strip().startswith(("{", "["))
        )
    return found


def _parse_llm_structured_output(content: str, schema: list[Any]) -> dict[str, Any]:
    specs = [item for item in schema if isinstance(item, dict) and item.get("name")]
    names = [item["name"] for item in specs]
    dicts = _collect_llm_dicts(content)
    best = max(
        dicts,
        key=lambda item: sum(1 for name in names if _has_output_value(item.get(name))) * 100 - len(item),
        default={},
    )
    merged = dict(best)
    ordered_dicts = sorted(
        dicts,
        key=lambda item: sum(1 for name in names if _has_output_value(item.get(name))),
        reverse=True,
    )
    for name in names:
        if not _has_output_value(merged.get(name)):
            for candidate in ordered_dicts:
                if _has_output_value(candidate.get(name)):
                    merged[name] = candidate[name]
                    break

    for spec in specs:
        name = spec["name"]
        value = merged.get(name)
        kind = spec.get("type")
        if isinstance(value, str) and kind in ("array", "object"):
            decoded = _decode_json_value(value)
            if isinstance(decoded, list if kind == "array" else dict):
                merged[name] = decoded

    # 模型有时会把完整 JSON 再编码进某一个字符串字段。只解开这一层包装，
    # 不把 JSON 原文当教案正文，也不覆盖已经从内层对象取得的干净字段。
    for name in names:
        value = merged.get(name)
        if not isinstance(value, str) or not value.lstrip().startswith("{"):
            continue
        nested = _decode_json_value(value)
        if not isinstance(nested, dict):
            continue
        for nested_name in names:
            nested_value = nested.get(nested_name)
            current_value = merged.get(nested_name)
            if not _has_output_value(nested_value):
                continue
            if not _has_output_value(current_value) or current_value == value:
                merged[nested_name] = nested_value

    if "lesson_plan" in names:
        body = merged.get("lesson_plan")
        if not _has_output_value(body) or isinstance(body, (dict, list)):
            if isinstance(body, (dict, list)):
                merged["lesson_plan"] = json.dumps(body, ensure_ascii=False)
            elif content.strip() and not content.lstrip().startswith(("{", "[")):
                merged["lesson_plan"] = content.strip()
            else:
                nested_body = next(
                    (
                        item.get("lesson_plan")
                        for item in ordered_dicts
                        if isinstance(item.get("lesson_plan"), str) and item.get("lesson_plan").strip()
                    ),
                    None,
                )
                if nested_body:
                    merged["lesson_plan"] = nested_body
        body_text = merged.get("lesson_plan") if isinstance(merged.get("lesson_plan"), str) else ""
        title_keys = [name for name in names if "title" in name]
        for title_key in title_keys:
            title_value = merged.get(title_key)
            if (
                not _has_output_value(title_value)
                or (isinstance(title_value, str) and title_value.lstrip().startswith("{"))
            ):
                heading = re.search(r"(?m)^#{1,6}\s+([^\n#][^\n]*)$", body_text)
                if heading:
                    merged[title_key] = heading.group(1).strip()
                elif isinstance(title_value, str):
                    try:
                        inner = json.loads(title_value)
                        if isinstance(inner, dict) and isinstance(inner.get(title_key), str):
                            merged[title_key] = inner[title_key]
                    except ValueError:
                        pass

    if len(names) == 1 and not best and content.strip():
        merged[names[0]] = content.strip()
    missing = [name for name in names if not _has_output_value(merged.get(name))]
    if missing:
        raise NodeExecutionError(
            "模型输出未满足节点 output_schema：缺少或为空字段 "
            + "、".join(repr(name) for name in missing)
            + "。系统不会把缺失字段填成 null 后冒充成功。",
            code="LLM_OUTPUT_SCHEMA_MISMATCH",
            retryable=True,
        )
    return merged


def _run_llm_node(
    node: dict[str, Any],
    scope: dict[str, Any],
    config: dict[str, Any],
    llm_fn: LLMFn | None,
    llm_stream_fn: LLMStreamFn | None = None,
    llm_events_fn: LLMEventsFn | None = None,
    on_token: Callable[[str], None] | None = None,
    on_thinking: Callable[[str], None] | None = None,
    retry_hint: str | None = None,
) -> dict[str, Any]:
    messages = _build_llm_messages(node, scope, config)
    if retry_hint and node.get("output_schema"):
        names = ", ".join(str(item.get("name")) for item in node["output_schema"] if isinstance(item, dict))
        messages = messages + [
            {
                "role": "user",
                "content": (
                    f"上一次输出不合格：{retry_hint}\n"
                    f"请重新输出完整 JSON 对象，必须且只需包含这些非空字段：{names}。"
                    "字段值直接写内容，严禁把 JSON 对象或 JSON 字符串再包进字符串字段。"
                ),
            }
        ]
    try:
        if llm_events_fn is not None:
            pieces: list[str] = []
            for event in llm_events_fn(messages):
                if isinstance(event, dict) and event.get("type") == "thinking":
                    thinking = str(event.get("text", ""))
                    if thinking and on_thinking is not None:
                        on_thinking(thinking)
                    continue
                text = event.get("text", "") if isinstance(event, dict) else str(event)
                if not text:
                    continue
                pieces.append(text)
                if on_token is not None:
                    on_token(text)
            content = "".join(pieces)
        elif llm_stream_fn is not None:
            pieces = []
            for piece in llm_stream_fn(messages):
                pieces.append(piece)
                if on_token is not None:
                    on_token(piece)
            content = "".join(pieces)
        elif llm_fn is not None:
            content = llm_fn(messages)
        else:
            raise NodeExecutionError(
                "LLM is not configured for runtime; set QWQ_LLM_API_KEY",
                code="LLM_NOT_CONFIGURED",
            )
    except (BrokenPipeError, ConnectionResetError):
        # The SSE client went away; abort the run instead of retrying.
        raise
    except NodeExecutionError:
        raise
    except LLMRequestError as exc:
        raise NodeExecutionError(str(exc), code="LLM_REQUEST_FAILED", retryable=True) from exc
    except Exception as exc:
        raise NodeExecutionError(f"LLM call failed: {exc}", code="LLM_REQUEST_FAILED", retryable=True) from exc
    if node.get("output_schema"):
        raw = _parse_llm_structured_output(content, node["output_schema"])
    else:
        raw = {"text": content}
    return _shape_outputs(node, raw)


def _json_pick(scope: dict[str, Any], path: str) -> Any:
    current: Any = scope
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.lstrip("-").isdigit():
            index = int(part)
            try:
                current = current[index]
            except IndexError as exc:
                raise NodeExecutionError(f"json_pick index out of range: {path}", code="INVALID_NODE_CONFIG") from exc
        else:
            raise NodeExecutionError(f"json_pick path not found: {path}", code="INVALID_NODE_CONFIG")
    return current


def _validate_public_url(url: str) -> None:
    """Reject http_get URLs that resolve to local/private network addresses."""
    try:
        net_guard.validate_public_url(url)
    except net_guard.InvalidURLScheme as exc:
        raise NodeExecutionError(
            "http_get only supports http/https URLs", code="INVALID_NODE_CONFIG"
        ) from exc
    except net_guard.UnresolvableURLHost as exc:
        raise NodeExecutionError(
            f"http_get could not resolve host: {exc}",
            code="TOOL_REQUEST_FAILED",
            retryable=True,
        ) from exc
    except net_guard.BlockedURLAddress as exc:
        raise NodeExecutionError(
            "http_get is not allowed to access local or private network addresses",
            code="SSRF_BLOCKED",
        ) from exc


def _render_mcp_arguments(value: Any, scope: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return render_template(value, scope)
    if isinstance(value, dict):
        return {k: _render_mcp_arguments(v, scope) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_mcp_arguments(item, scope) for item in value]
    return value


def _run_tool_node(
    node: dict[str, Any],
    scope: dict[str, Any],
    config: dict[str, Any],
    allow_mcp: bool = True,
) -> dict[str, Any]:
    tool_name = str(config.get("tool_name") or config.get("tool") or "echo").strip()
    if tool_name == "echo":
        return _shape_outputs(node, {"text": json.dumps(scope, ensure_ascii=False, default=str)})
    if tool_name == "now":
        now = _now_iso()
        return _shape_outputs(node, {"now": now, "text": now})
    if tool_name == "calculator":
        expression = config.get("expression")
        if not isinstance(expression, str) or not expression.strip():
            raise NodeExecutionError("calculator requires config.expression", code="INVALID_NODE_CONFIG")
        try:
            value = evaluate_expression(expression, scope)
        except SafeExprError as exc:
            raise NodeExecutionError(str(exc), code="EXPRESSION_ERROR") from exc
        return _shape_outputs(node, {"value": value, "result": value, "text": str(value)})
    if tool_name == "json_pick":
        path = config.get("path") or config.get("key")
        if not isinstance(path, str) or not path:
            raise NodeExecutionError("json_pick requires config.path", code="INVALID_NODE_CONFIG")
        value = _json_pick(scope, path)
        return _shape_outputs(node, {"value": value, "text": value})
    if tool_name == "http_get":
        url = config.get("url")
        if not isinstance(url, str) or not url.strip():
            raise NodeExecutionError("http_get requires config.url", code="INVALID_NODE_CONFIG")
        url = render_template(url, scope)
        if not url.startswith(("http://", "https://")):
            raise NodeExecutionError("http_get only supports http/https URLs", code="INVALID_NODE_CONFIG")
        _validate_public_url(url)
        # Pins the resolved address at connect time unless a proxy is in use.
        opener = net_guard.public_opener_for(url)
        try:
            with opener.open(url, timeout=15) as response:
                body = response.read(200_000)
                text = body.decode("utf-8", "replace")
                return _shape_outputs(node, {"status": response.status, "text": text})
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            raise NodeExecutionError(f"http_get failed: {exc}", code="TOOL_REQUEST_FAILED", retryable=True) from exc
    if tool_name == "mcp":
        if not allow_mcp:
            raise NodeExecutionError(
                mcp_client.MCP_MEMBER_FORBIDDEN_MESSAGE,
                code="MCP_FORBIDDEN",
                retryable=False,
            )
        server_name = str(config.get("mcp_server") or "").strip()
        mcp_tool = str(config.get("mcp_tool") or "").strip()
        if not server_name or server_name not in mcp_client.MCP_SERVERS:
            raise NodeExecutionError(
                f"MCP 服务 {server_name!r} 不在已配置服务列表中",
                code="INVALID_MCP_SERVER",
                retryable=False,
            )
        if not mcp_tool:
            raise NodeExecutionError(
                "MCP 节点缺少非空的 config.mcp_tool",
                code="INVALID_MCP_TOOL",
                retryable=False,
            )
        raw_args = config.get("arguments", {})
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            raise NodeExecutionError(
                "MCP config.arguments 必须是 JSON 对象",
                code="INVALID_MCP_ARGUMENTS",
                retryable=False,
            )
        rendered_args = _render_mcp_arguments(raw_args, scope)
        try:
            mcp_result = mcp_client.call_mcp_tool(mcp_tool, rendered_args, server_name=server_name)
        except mcp_client.McpError as exc:
            if exc.code == "TIMEOUT":
                err_code, retryable = "MCP_TIMEOUT", True
            elif exc.code in ("SPAWN_FAILED", "PROCESS_EXITED", "BROKEN_PIPE", "UNKNOWN_SERVER"):
                err_code, retryable = f"MCP_{exc.code}", False
            else:
                err_code, retryable = "MCP_TRANSPORT_ERROR", False
            raise NodeExecutionError(
                f"MCP 调用失败：{exc}",
                code=err_code,
                retryable=retryable,
            ) from exc
        if not isinstance(mcp_result, dict) or mcp_result.get("isError"):
            detail = mcp_client.extract_text(mcp_result if isinstance(mcp_result, dict) else {})
            raise NodeExecutionError(
                f"MCP 工具返回错误：{detail or '未知外部工具错误'}",
                code="MCP_TOOL_ERROR",
                retryable=False,
            )
        text = mcp_client.extract_text(mcp_result)
        parsed: Any = text
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = text
        return _shape_outputs(node, {"text": text, "result": parsed})
    raise NodeExecutionError(
        f"unknown tool_name {tool_name!r}; available: echo, now, calculator, json_pick, http_get, mcp",
        code="UNKNOWN_TOOL",
    )


def _run_transform_node(node: dict[str, Any], scope: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    template = config.get("template")
    if isinstance(template, str) and template:
        rendered = render_template(template, scope)
    else:
        rendered = json.dumps(scope, ensure_ascii=False, indent=2, default=str)
    return _shape_outputs(node, {"text": rendered})


def _run_validation_node(node: dict[str, Any], scope: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    expression = config.get("expression") or config.get("check") or config.get("condition")
    if not isinstance(expression, str) or not expression.strip():
        raise NodeExecutionError("validation node requires config.expression", code="INVALID_NODE_CONFIG")
    try:
        ok = bool(evaluate_expression(expression, scope))
    except SafeExprError as exc:
        raise NodeExecutionError(str(exc), code="EXPRESSION_ERROR") from exc
    if not ok:
        message = config.get("message") or f"validation failed for node {node['id']!r}"
        raise NodeExecutionError(str(message), code="VALIDATION_FAILED")
    return _shape_outputs(node, {"valid": True, "text": "ok"})


def _run_condition_node(
    node: dict[str, Any], scope: dict[str, Any], config: dict[str, Any], labels: list[str]
) -> tuple[dict[str, Any], str | None]:
    expression = config.get("expression") or config.get("condition") or config.get("check")
    if not isinstance(expression, str) or not expression.strip():
        raise NodeExecutionError("condition node requires config.expression", code="INVALID_NODE_CONFIG")
    try:
        truth = bool(evaluate_expression(expression, scope))
    except SafeExprError as exc:
        raise NodeExecutionError(str(exc), code="EXPRESSION_ERROR") from exc

    chosen: str | None = None
    if labels:
        true_label = config.get("true_label")
        false_label = config.get("false_label")
        if truth and isinstance(true_label, str) and true_label:
            if true_label not in labels:
                raise NodeExecutionError(
                    f"true_label {true_label!r} is not an outgoing edge label",
                    code="INVALID_NODE_CONFIG",
                )
            chosen = true_label
        elif not truth and isinstance(false_label, str) and false_label:
            if false_label not in labels:
                raise NodeExecutionError(
                    f"false_label {false_label!r} is not an outgoing edge label",
                    code="INVALID_NODE_CONFIG",
                )
            chosen = false_label
        else:
            truthy = {"true", "yes", "pass", "passed", "ok", "success", "continue", "1"}
            falsy = {"false", "no", "fail", "failed", "error", "stop", "0"}
            aliases = truthy if truth else falsy
            chosen = next((label for label in labels if label.lower() in aliases), None)
            if chosen is None:
                if len(labels) == 1:
                    chosen = labels[0]
                else:
                    chosen = labels[0] if truth else labels[1]

    raw: dict[str, Any] = {"result": truth}
    if chosen is not None:
        raw["label"] = chosen
        raw["branch"] = chosen
    return _shape_outputs(node, raw), chosen


# ---------------------------------------------------------------------------
# Workflow execution
# ---------------------------------------------------------------------------


def _topological_order(nodes: list[dict[str, Any]], connections: list[dict[str, Any]]) -> list[str]:
    ids = [node["id"] for node in nodes]
    indegree = {node_id: 0 for node_id in ids}
    outgoing: dict[str, list[str]] = {node_id: [] for node_id in ids}
    for connection in connections:
        outgoing[connection["source"]].append(connection["target"])
        indegree[connection["target"]] += 1
    queue = deque(node_id for node_id in ids if indegree[node_id] == 0)
    order: list[str] = []
    while queue:
        node_id = queue.popleft()
        order.append(node_id)
        for target in outgoing[node_id]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    if len(order) != len(ids):
        raise ValueError("workflow graph is not a DAG")
    return order


def _collect_workflow_outputs(
    workflow: dict[str, Any],
    pool: dict[str, Any],
    node_results: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    declared = [
        item.get("name")
        for item in (workflow.get("output_schema") or [])
        if isinstance(item, dict) and item.get("name")
    ]
    outputs: dict[str, Any] = {}
    for name in declared:
        if name in pool:
            outputs[name] = pool[name]
    if not outputs:
        has_outgoing = {node["id"]: False for node in workflow["nodes"]}
        for connection in workflow["connections"]:
            has_outgoing[connection["source"]] = True
        for node_id, result in node_results.items():
            if result.get("status") == "succeeded" and not has_outgoing.get(node_id, False):
                outputs.update(result.get("outputs", {}))
    return _json_safe(outputs)


def execute_workflow(
    workflow: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    *,
    llm_fn: LLMFn | None = None,
    llm_stream_fn: LLMStreamFn | None = None,
    llm_events_fn: LLMEventsFn | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    allow_mcp: bool = True,
    validate_ir: bool = True,
) -> dict[str, Any]:
    """Execute a validated Workflow IR and return an Execution Context.

    When ``on_event`` is provided it receives live progress events:
    ``workflow_started``, ``node_started``, ``attempt_started``,
    ``node_token``, ``node_thinking``, ``attempt_finished``,
    ``node_finished``, ``node_skipped`` and ``workflow_finished``.  Token and
    thinking events are for progress display only: node content is always
    fully aggregated (content pieces only, never thinking) before parsing,
    and validation of the resulting context happens only after the run
    completes.
    """

    if not isinstance(workflow, dict):
        raise ValueError("workflow must be a JSON object")
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be an object")

    if validate_ir:
        validation = validate_workflow(workflow)
        if not validation.is_valid:
            details = "; ".join(f"{issue.path}: {issue.code}" for issue in validation.errors[:5])
            raise ValueError(f"workflow is invalid: {details}")

    nodes = workflow["nodes"]
    connections = workflow["connections"]
    node_map = {node["id"]: node for node in nodes}
    outgoing: dict[str, list[tuple[int, dict[str, Any]]]] = {node["id"]: [] for node in nodes}
    incoming: dict[str, list[tuple[int, dict[str, Any]]]] = {node["id"]: [] for node in nodes}
    for edge_index, connection in enumerate(connections):
        outgoing[connection["source"]].append((edge_index, connection))
        incoming[connection["target"]].append((edge_index, connection))

    topo_order = _topological_order(nodes, connections)

    strategy = (workflow.get("error_handling") or {}).get("strategy", "fail_fast")
    max_retries = workflow.get("error_handling", {}).get("max_retries", 3)
    if strategy == "retry_then_fail":
        if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
            max_retries = 3
        max_attempts = max_retries + 1
    else:
        max_attempts = 1

    run_id = "run_" + uuid.uuid4().hex[:12]
    started_at = _now_iso()

    def emit(event_type: str, **fields: Any) -> None:
        if on_event is not None:
            on_event({"type": event_type, **fields})

    emit(
        "workflow_started",
        run_id=run_id,
        workflow_id=workflow["id"],
        workflow_version=workflow["version"],
    )
    execution_order: list[str] = []
    node_results: dict[str, dict[str, Any]] = {
        node_id: {"status": "pending", "attempts": []} for node_id in node_map
    }
    edge_active = [False] * len(connections)
    pool: dict[str, Any] = dict(inputs)
    workflow_error: dict[str, Any] | None = None
    stopped = False

    for node_id in topo_order:
        node = node_map[node_id]
        node_type = node["type"]
        config = node.get("config") if isinstance(node.get("config"), dict) else {}

        if stopped:
            node_results[node_id] = {
                "status": "skipped",
                "attempts": [],
                "skip_reason": "workflow stopped after a node failed",
            }
            emit("node_skipped", node_id=node_id, reason="workflow stopped after a node failed")
            continue

        incoming_edges = incoming[node_id]
        if incoming_edges:
            runnable = any(
                edge_active[index] and node_results[connection["source"]]["status"] == "succeeded"
                for index, connection in incoming_edges
            )
            if not runnable:
                node_results[node_id] = {
                    "status": "skipped",
                    "attempts": [],
                    "skip_reason": "no active upstream branch",
                }
                emit("node_skipped", node_id=node_id, reason="no active upstream branch")
                continue

        scope = dict(pool)
        node_inputs = scope
        execution_order.append(node_id)
        emit("node_started", node_id=node_id, node_type=node_type)

        attempts: list[dict[str, Any]] = []
        node_started_at: str | None = None
        outputs: dict[str, Any] = {}
        branch_taken: str | None = None
        error: dict[str, Any] | None = None
        status = "failed"

        labels = [
            str(connection.get("label"))
            for _, connection in outgoing[node_id]
            if connection.get("label")
        ] if node_type == "condition" else []

        for attempt_no in range(1, max_attempts + 1):
            attempt_started = _now_iso()
            if node_started_at is None:
                node_started_at = attempt_started
            emit("attempt_started", node_id=node_id, attempt=attempt_no)
            try:
                if node_type == "condition":
                    outputs, branch_taken = _run_condition_node(node, scope, config, labels)
                elif node_type == "llm":
                    if llm_fn is None and llm_stream_fn is None and llm_events_fn is None:
                        raise NodeExecutionError(
                            "LLM is not configured for runtime; set QWQ_LLM_API_KEY",
                            code="LLM_NOT_CONFIGURED",
                        )
                    outputs = _run_llm_node(
                        node,
                        scope,
                        config,
                        llm_fn,
                        llm_stream_fn=llm_stream_fn,
                        llm_events_fn=llm_events_fn,
                        on_token=lambda piece: emit(
                            "node_token", node_id=node_id, attempt=attempt_no, content=piece
                        ),
                        on_thinking=lambda piece: emit(
                            "node_thinking", node_id=node_id, attempt=attempt_no, content=piece
                        ),
                        retry_hint=(error.get("message") if attempt_no > 1 and error else None),
                    )
                elif node_type == "tool":
                    outputs = _run_tool_node(node, scope, config, allow_mcp=allow_mcp)
                elif node_type == "transform":
                    outputs = _run_transform_node(node, scope, config)
                elif node_type == "validation":
                    outputs = _run_validation_node(node, scope, config)
                else:
                    raise NodeExecutionError(
                        f"unsupported node type {node_type!r}", code="UNSUPPORTED_NODE_TYPE"
                    )
                attempt_ended = _now_iso()
                attempts.append(
                    {
                        "attempt": attempt_no,
                        "status": "succeeded",
                        "started_at": attempt_started,
                        "ended_at": attempt_ended,
                    }
                )
                emit("attempt_finished", node_id=node_id, attempt=attempt_no, status="succeeded")
                status = "succeeded"
                break
            except (BrokenPipeError, ConnectionResetError):
                raise
            except NodeExecutionError as exc:
                attempt_ended = _now_iso()
                err = {"code": exc.code, "message": str(exc)}
                attempts.append(
                    {
                        "attempt": attempt_no,
                        "status": "failed",
                        "started_at": attempt_started,
                        "ended_at": attempt_ended,
                        "error": err,
                    }
                )
                emit("attempt_finished", node_id=node_id, attempt=attempt_no, status="failed", error=err)
                error = err
                if not exc.retryable or attempt_no >= max_attempts:
                    break
            except Exception as exc:  # defensive: unexpected node failure
                attempt_ended = _now_iso()
                err = {"code": "NODE_EXCEPTION", "message": str(exc) or type(exc).__name__}
                attempts.append(
                    {
                        "attempt": attempt_no,
                        "status": "failed",
                        "started_at": attempt_started,
                        "ended_at": attempt_ended,
                        "error": err,
                    }
                )
                emit("attempt_finished", node_id=node_id, attempt=attempt_no, status="failed", error=err)
                error = err
                break

        node_ended_at = _now_iso()

        if status == "succeeded":
            result: dict[str, Any] = {
                "status": "succeeded",
                "inputs": node_inputs,
                "outputs": _json_safe(outputs),
                "started_at": node_started_at or node_ended_at,
                "ended_at": node_ended_at,
                "attempts": attempts,
            }
            if node_type == "condition" and branch_taken is not None and outgoing[node_id]:
                result["branch_taken"] = branch_taken
            node_results[node_id] = result
            if isinstance(outputs, dict):
                pool.update(outputs)
            for edge_index, connection in outgoing[node_id]:
                if node_type == "condition":
                    edge_active[edge_index] = connection.get("label") == branch_taken
                else:
                    edge_active[edge_index] = True
            if node_type == "condition" and branch_taken is not None:
                emit("node_finished", node_id=node_id, status="succeeded", branch_taken=branch_taken)
            else:
                emit("node_finished", node_id=node_id, status="succeeded")
        else:
            node_results[node_id] = {
                "status": "failed",
                "inputs": node_inputs,
                "outputs": {},
                "started_at": node_started_at or node_ended_at,
                "ended_at": node_ended_at,
                "attempts": attempts,
                "error": error or {"code": "NODE_EXECUTION_ERROR", "message": "unknown node failure"},
            }
            workflow_error = {
                "code": "NODE_EXECUTION_FAILED",
                "message": f"node {node_id!r} failed: {(error or {}).get('message', 'unknown error')}",
                "details": {"node_id": node_id},
            }
            stopped = True
            emit("node_finished", node_id=node_id, status="failed", error=error)

    final_status = "failed" if stopped else "succeeded"
    ended_at = _now_iso()
    if workflow_error is not None:
        emit("workflow_finished", status=final_status, error=workflow_error)
    else:
        emit("workflow_finished", status=final_status)
    context: dict[str, Any] = {
        "run_id": run_id,
        "workflow_id": workflow["id"],
        "workflow_version": workflow["version"],
        "status": final_status,
        "inputs": _json_safe(inputs),
        "outputs": _collect_workflow_outputs(workflow, pool, node_results),
        "started_at": started_at,
        "ended_at": ended_at,
        "execution_order": execution_order,
        "node_results": node_results,
    }
    if workflow_error is not None:
        context["error"] = workflow_error
    return context
