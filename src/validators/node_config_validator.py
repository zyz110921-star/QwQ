"""Pre-run validation for QwQ runtime node ``config`` conventions.

Kept separate from :mod:`workflow_validator` (the platform-neutral IR contract):
these rules encode the config conventions of the built-in Python executor.
"""

from __future__ import annotations

import re
from typing import Any

from src.core.mcp_client import MCP_SERVERS
from src.core.executor import extract_template_paths
from src.validators.workflow_validator import (
    ValidationIssue,
    ValidationResult,
    validate_workflow,
)

__all__ = [
    "TOOL_WHITELIST",
    "validate_node_configs",
    "validate_runtime_workflow",
]

TOOL_WHITELIST: tuple[str, ...] = (
    "echo",
    "now",
    "calculator",
    "json_pick",
    "http_get",
    "mcp",
)
_TOOL_LIST_TEXT = "、".join(TOOL_WHITELIST)


def _non_empty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _label(value: str) -> str:
    return value[:60] + "…" if len(value) > 60 else value


def _known_output_roots(node: dict[str, Any]) -> tuple[set[str], bool]:
    """Return (known root names, has unpredictable extra roots) for a node."""
    schema = node.get("output_schema")
    names = [
        str(item["name"]).strip()
        for item in (schema if isinstance(schema, list) else [])
        if isinstance(item, dict) and _non_empty(item.get("name"))
    ]
    if names:
        return set(names), False

    node_type = node.get("type")
    if node_type == "llm":
        return {"text"}, True
    if node_type == "transform":
        return {"text"}, False
    if node_type == "condition":
        return {"result", "label", "branch"}, False
    if node_type == "validation":
        return {"valid", "text"}, False
    if node_type == "tool":
        cfg = node.get("config") if isinstance(node.get("config"), dict) else {}
        tool = str(cfg.get("tool_name") or cfg.get("tool") or "echo")
        mapping = {
            "echo": {"text"},
            "now": {"now", "text"},
            "calculator": {"value", "result", "text"},
            "json_pick": {"value", "text"},
            "http_get": {"status", "text"},
            "mcp": {"text", "result"},
        }
        return set(mapping.get(tool, set())), False
    return set(), True


def _template_fields(node: dict[str, Any], config: dict[str, Any]) -> list[tuple[str, Any, str]]:
    node_type = node.get("type")
    if node_type == "transform":
        return [("template", config.get("template"), "模板 config.template")]
    if node_type == "llm":
        return [("prompt_template", config.get("prompt_template"), "提示词模板 config.prompt_template")]
    if node_type == "tool" and config.get("tool_name") == "http_get":
        return [("url", config.get("url"), "请求地址 config.url")]
    if node_type == "tool" and config.get("tool_name") == "mcp":
        strings: list[str] = []
        args = config.get("arguments")
        if isinstance(args, dict):
            for value in args.values():
                if isinstance(value, str):
                    strings.append(value)
        return [("arguments", " ".join(strings), "MCP 参数 config.arguments")]
    return []


def validate_node_configs(workflow: dict[str, Any]) -> tuple[ValidationIssue, ...]:
    if not isinstance(workflow, dict):
        return ()
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return ()
    raw_connections = workflow.get("connections")
    connections = raw_connections if isinstance(raw_connections, list) else []

    outgoing_labels: dict[str, list[str]] = {}
    for conn in connections:
        if not isinstance(conn, dict):
            continue
        source = conn.get("source")
        label = conn.get("label")
        if isinstance(source, str) and _non_empty(label):
            outgoing_labels.setdefault(source, []).append(label)

    issues: list[ValidationIssue] = []
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        config = node.get("config")
        if not isinstance(config, dict):
            continue
        node_type = node.get("type")
        node_id = str(node.get("id", index))
        display = f"{node.get('name') or node_id}（{node_id}）"
        base = f"/nodes/{index}/config"

        if node_type == "llm":
            if not (_non_empty(config.get("prompt")) or _non_empty(config.get("prompt_template"))):
                issues.append(
                    ValidationIssue(
                        code="MISSING_LLM_PROMPT",
                        path=f"{base}/prompt",
                        message=(
                            f"LLM 节点「{display}」缺少非空的任务提示词（config.prompt）："
                            "请写明要模型完成的具体任务，避免空跑。"
                        ),
                    )
                )
        elif node_type == "tool":
            tool_name = config.get("tool_name")
            if not _non_empty(tool_name):
                issues.append(
                    ValidationIssue(
                        code="MISSING_TOOL_NAME",
                        path=f"{base}/tool_name",
                        message=(
                            f"工具节点「{display}」未选择工具（config.tool_name）。"
                            f"可用工具：{_TOOL_LIST_TEXT}。"
                        ),
                    )
                )
            elif tool_name not in TOOL_WHITELIST:
                issues.append(
                    ValidationIssue(
                        code="UNKNOWN_TOOL_NAME",
                        path=f"{base}/tool_name",
                        message=(
                            f"工具节点「{display}」的 tool_name 为 {_label(tool_name)!r}，不在工具白名单内。"
                            f"支持的工具有：{_TOOL_LIST_TEXT}。请改成白名单内的工具。"
                        ),
                    )
                )
            elif tool_name == "calculator":
                if not _non_empty(config.get("expression")):
                    issues.append(
                        ValidationIssue(
                            code="INVALID_TOOL_PARAMS",
                            path=f"{base}/expression",
                            message=(
                                f"工具节点「{display}」（calculator）缺少非空的表达式 config.expression，"
                                "例如 len(items) > 0 或 1 + 2。"
                            ),
                        )
                    )
            elif tool_name == "json_pick":
                if not (_non_empty(config.get("path")) or _non_empty(config.get("key"))):
                    issues.append(
                        ValidationIssue(
                            code="INVALID_TOOL_PARAMS",
                            path=f"{base}/path",
                            message=(
                                f"工具节点「{display}」（json_pick）缺少非空的取值路径 config.path，"
                                "例如 data.items.0。"
                            ),
                        )
                    )
            elif tool_name == "http_get":
                url = config.get("url")
                if not _non_empty(url):
                    issues.append(
                        ValidationIssue(
                            code="INVALID_TOOL_PARAMS",
                            path=f"{base}/url",
                            message=(
                                f"工具节点「{display}」（http_get）缺少非空的请求地址 config.url，"
                                "必须以 http:// 或 https:// 开头。"
                            ),
                        )
                    )
                elif "{" not in url and not re.match(r"^https?://", url, re.I):
                    issues.append(
                        ValidationIssue(
                            code="INVALID_TOOL_PARAMS",
                            path=f"{base}/url",
                            message=(
                                f"工具节点「{display}」（http_get）的 config.url 格式不对：{_label(url)!r}，"
                                "必须以 http:// 或 https:// 开头。"
                            ),
                        )
                    )
            elif tool_name == "mcp":
                server_name = config.get("mcp_server")
                available_servers = "、".join(repr(k) for k in MCP_SERVERS)
                if not _non_empty(server_name) or server_name not in MCP_SERVERS:
                    issues.append(
                        ValidationIssue(
                            code="INVALID_MCP_SERVER",
                            path=f"{base}/mcp_server",
                            message=(
                                f"MCP 工具节点「{display}」的 config.mcp_server 无效或未填写"
                                f"（当前值：{server_name!r}）。必须在已配置的 MCP 服务列表中：{available_servers}。"
                            ),
                        )
                    )
                if not _non_empty(config.get("mcp_tool")):
                    issues.append(
                        ValidationIssue(
                            code="MISSING_MCP_TOOL",
                            path=f"{base}/mcp_tool",
                            message=(
                                f"MCP 工具节点「{display}」缺少非空的 config.mcp_tool（外部 MCP 工具名），"
                                "不要把外部工具名写进 tool_name（tool_name 固定填 'mcp'）。"
                            ),
                        )
                    )
                arguments = config.get("arguments", {})
                if arguments is not None and not isinstance(arguments, dict):
                    issues.append(
                        ValidationIssue(
                            code="INVALID_MCP_ARGUMENTS",
                            path=f"{base}/arguments",
                            message=(
                                f"MCP 工具节点「{display}」的 config.arguments 必须是 JSON 对象（字典），"
                                "可选参数，默认 {}。"
                            ),
                        )
                    )
        elif node_type == "condition":
            if not _non_empty(config.get("expression")):
                issues.append(
                    ValidationIssue(
                        code="MISSING_CONDITION_EXPRESSION",
                        path=f"{base}/expression",
                        message=(
                            f"条件节点「{display}」缺少非空的判断表达式 config.expression，"
                            "例如 score >= 60。"
                        ),
                    )
                )
            labels = outgoing_labels.get(node_id, [])
            labels_text = "、".join(repr(item) for item in labels) if labels else "（无带标签的出边）"
            for key, missing_code, mismatch_code in (
                ("true_label", "MISSING_CONDITION_TRUE_LABEL", "CONDITION_TRUE_LABEL_MISMATCH"),
                ("false_label", "MISSING_CONDITION_FALSE_LABEL", "CONDITION_FALSE_LABEL_MISMATCH"),
            ):
                value = config.get(key)
                label_cn = "真分支" if key == "true_label" else "假分支"
                if not _non_empty(value):
                    issues.append(
                        ValidationIssue(
                            code=missing_code,
                            path=f"{base}/{key}",
                            message=(
                                f"条件节点「{display}」缺少{label_cn}标签 config.{key}；"
                                f"当前出边标签为：{labels_text}。请填写与其中一条出边一致的标签。"
                            ),
                        )
                    )
                elif value not in labels:
                    issues.append(
                        ValidationIssue(
                            code=mismatch_code,
                            path=f"{base}/{key}",
                            message=(
                                f"条件节点「{display}」的 config.{key} 为 {value!r}，"
                                f"不在该节点的出边标签中（当前出边标签：{labels_text}）。"
                                f"请把 {key} 改成其中一条出边的标签，或修改对应连线的标签。"
                            ),
                        )
                    )

        template_fields = _template_fields(node, config)
        if template_fields:
            available_roots: set[str] = set()
            has_unknown_roots = False
            for input_item in (workflow.get("input_schema") or []):
                if isinstance(input_item, dict) and _non_empty(input_item.get("name")):
                    available_roots.add(str(input_item["name"]).strip())
            for other_index, other_node in enumerate(nodes):
                if other_index == index or not isinstance(other_node, dict):
                    continue
                names, unknown = _known_output_roots(other_node)
                available_roots |= names
                has_unknown_roots = has_unknown_roots or unknown

            reported_paths: set[str] = set()
            for field_key, field_value, field_label in template_fields:
                for ref_path in extract_template_paths(field_value):
                    if ref_path in reported_paths:
                        continue
                    reported_paths.add(ref_path)
                    root_name = ref_path.split(".", 1)[0]
                    if root_name not in available_roots and not has_unknown_roots:
                        roots_text = "、".join(sorted(available_roots)) if available_roots else "（无）"
                        issues.append(
                            ValidationIssue(
                                code="UNKNOWN_TEMPLATE_VARIABLE",
                                path=f"{base}/{field_key}",
                                message=(
                                    f"节点「{display}」的{field_label} 引用了模板变量 {{{ref_path}}}，"
                                    f"但变量池中没有名为 {root_name!r} 的输入或输出字段。"
                                    f"可用顶层变量有：{roots_text}。请修正模板占位符名称。"
                                ),
                            )
                        )
    return tuple(issues)


def validate_runtime_workflow(workflow: dict[str, Any]) -> ValidationResult:
    ir_result = validate_workflow(workflow)
    config_issues = validate_node_configs(workflow)
    seen: set[tuple[str, str]] = set()
    merged: list[ValidationIssue] = []
    for issue in (*ir_result.errors, *config_issues):
        key = (issue.code, issue.path)
        if key in seen:
            continue
        seen.add(key)
        merged.append(issue)
    merged.sort(key=lambda item: (item.path, item.code))
    return ValidationResult(tuple(merged))
