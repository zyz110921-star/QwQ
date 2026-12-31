"""Lightweight goal-drift checks for generated workflows (not user-edited IR)."""

from __future__ import annotations

from typing import Any

from src.validators.workflow_validator import ValidationIssue

_DELIVERABLE_GROUPS: tuple[dict[str, Any], ...] = (
    {
        "label": "教案 / 教学设计",
        "triggers": ("教案", "教学设计", "授课方案", "lesson plan", "lesson_plan"),
        "aliases": (
            "教案",
            "教学设计",
            "授课方案",
            "lesson plan",
            "lesson_plan",
            "teaching plan",
            "teaching_plan",
        ),
        "hint": "禁止把教案替换为思维导图、成绩分析、学习计划或其他邻近任务；最终节点必须产出完整可用的教案正文（教学目标、重难点、教学过程、板书/作业设计等，按用户要求调整）。",
    },
    {
        "label": "思维导图",
        "triggers": ("思维导图", "脑图", "mind map", "mindmap"),
        "aliases": ("思维导图", "脑图", "mind map", "mindmap", "mind_map"),
        "hint": "用户明确要求思维导图，最终交付物必须围绕思维导图产出，不要替换成其他任务。",
    },
)


def _schema_text(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    parts: list[str] = []
    for item in items:
        if isinstance(item, dict):
            for key in ("name", "description"):
                if isinstance(item.get(key), str):
                    parts.append(item[key])
    return parts


def goal_alignment_issues(requirement: str, workflow: Any) -> tuple[ValidationIssue, ...]:
    if not isinstance(requirement, str) or not isinstance(workflow, dict):
        return ()
    requirement_lower = requirement.lower()
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return ()
    outgoing_sources = {
        edge.get("source")
        for edge in (workflow.get("connections") or [])
        if isinstance(edge, dict)
    }
    node_map = {
        node["id"]: node
        for node in nodes
        if isinstance(node, dict) and isinstance(node.get("id"), str)
    }
    sink_ids = [
        node["id"]
        for node in nodes
        if isinstance(node, dict) and isinstance(node.get("id"), str) and node["id"] not in outgoing_sources
    ]
    if not sink_ids:
        sink_ids = list(node_map)

    focus_parts: list[str] = []
    if isinstance(workflow.get("name"), str):
        focus_parts.append(workflow["name"])
    focus_parts.extend(_schema_text(workflow.get("output_schema")))
    for node_id in sink_ids:
        node = node_map.get(node_id) or {}
        if isinstance(node.get("name"), str):
            focus_parts.append(node["name"])
        focus_parts.extend(_schema_text(node.get("output_schema")))
        config = node.get("config")
        if isinstance(config, dict):
            for key in ("prompt", "prompt_template", "instruction", "template"):
                if isinstance(config.get(key), str):
                    focus_parts.append(config[key])

    haystack = "\n".join(focus_parts).lower()
    issues: list[ValidationIssue] = []
    for group in _DELIVERABLE_GROUPS:
        requested = any(trigger.lower() in requirement_lower for trigger in group["triggers"])
        present = any(alias.lower() in haystack for alias in group["aliases"])
        if requested and not present:
            issues.append(
                ValidationIssue(
                    "GOAL_MISMATCH",
                    "/name",
                    f"生成结果跑偏：用户要求的是「{group['label']}」，但最终交付部分没有体现该目标。"
                    + group["hint"]
                    + f"请严格围绕原始需求重新生成完整工作流：{requirement.strip()[:160]}",
                )
            )
    return tuple(issues)
