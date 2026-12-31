"""Core generation pipeline: requirement -> agent -> validator.

The pipeline is deliberately small: it asks an agent for Workflow IR, runs the
deterministic Python validator, and gives the agent one repair round with the
validator's structured errors.  It never treats LLM output as validated by
itself: only :func:`validate_workflow` decides ``is_valid``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from src.agents.workflow_ir_agent import WorkflowParseError, extract_json_object
from src.core.goal_alignment import goal_alignment_issues
from src.validators.node_config_validator import validate_runtime_workflow
from src.validators.workflow_validator import ValidationIssue, ValidationResult


@dataclass(frozen=True)
class PipelineResult:
    mode: str
    attempts: int
    workflow: dict[str, Any] | None
    is_valid: bool
    errors: tuple[ValidationIssue, ...]
    error: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "attempts": self.attempts,
            "workflow": self.workflow,
            "validation": {
                "is_valid": self.is_valid,
                "errors": [
                    {"code": issue.code, "path": issue.path, "message": issue.message}
                    for issue in self.errors
                ],
            },
            "error": self.error,
        }


def _feedback_from(errors: Sequence[ValidationIssue]) -> str:
    lines = [
        f"- {issue.path or '/'} [{issue.code}] {issue.message}" for issue in errors
    ]
    return "校验器发现的错误：\n" + "\n".join(lines)


def _validate_candidate(requirement: str, candidate: dict[str, Any]) -> ValidationResult:
    structural = validate_runtime_workflow(candidate)
    issues = list(structural.errors) + list(goal_alignment_issues(requirement, candidate))
    deduped: list[ValidationIssue] = []
    seen: set[tuple[str, str]] = set()
    for issue in issues:
        key = (issue.code, issue.path)
        if key not in seen:
            seen.add(key)
            deduped.append(issue)
    return ValidationResult(tuple(deduped))


def generate_and_validate(
    requirement: str,
    agent: Any,
    *,
    max_attempts: int = 2,
) -> PipelineResult:
    """Generate IR from ``requirement`` and validate it.

    Attempt 1 is the initial generation; later attempts feed the validator's
    structured errors back to the agent for repair.  Raises ``ValueError`` for
    invalid arguments and lets transport errors (for example
    ``LLMRequestError``) propagate to the caller.
    """

    if not isinstance(requirement, str) or not requirement.strip():
        raise ValueError("requirement must be a non-empty string")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    last_workflow: dict[str, Any] | None = None
    last_errors: tuple[ValidationIssue, ...] = ()
    last_error: str | None = None
    feedback: str | None = None
    attempts = 0

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        try:
            candidate = agent.generate(requirement.strip(), feedback=feedback)
        except WorkflowParseError as exc:
            last_error = f"JSON parse failed: {exc}"
            feedback = (
                f"- 上一次输出不是合法 JSON 对象：{exc}。请只输出一个完整的 JSON 对象。"
            )
            continue

        if not isinstance(candidate, dict):
            last_error = "agent returned a non-object workflow"
            feedback = "- 上一次输出必须是 JSON 对象。"
            continue

        last_workflow = candidate
        result = _validate_candidate(requirement.strip(), candidate)
        if result.is_valid:
            return PipelineResult(
                mode=agent.mode,
                attempts=attempts,
                workflow=candidate,
                is_valid=True,
                errors=(),
            )

        last_errors = result.errors
        last_error = None
        feedback = _feedback_from(result.errors)

    if last_workflow is None:
        return PipelineResult(
            mode=agent.mode,
            attempts=attempts,
            workflow=None,
            is_valid=False,
            errors=(),
            error=last_error or "agent produced no workflow",
        )
    return PipelineResult(
        mode=agent.mode,
        attempts=attempts,
        workflow=last_workflow,
        is_valid=False,
        errors=last_errors,
        error=last_error,
    )


def generate_and_validate_stream(
    requirement: str,
    agent: Any,
    *,
    max_attempts: int = 2,
):
    """Yield progress events for the generation pipeline.

    Event shapes:

    - ``{"type": "status", "stage": "generating", "attempt": n, "max_attempts": m}``
      before each generation attempt;
    - ``{"type": "token", "content": piece}`` for each assistant content
      piece, when the agent exposes ``generate_stream``;
    - ``{"type": "thinking", "content": piece}`` for each reasoning piece,
      when the agent exposes ``generate_stream_events``;
    - ``{"type": "status", "stage": "validating", "attempt": n}`` before the
      validator runs;
    - a final ``{"type": "result", "result": PipelineResult}``.

    Semantics match :func:`generate_and_validate`: the validator alone decides
    ``is_valid`` and transport errors (for example ``LLMRequestError``)
    propagate to the caller.  Agents without ``generate_stream`` simply emit
    no token events.
    """

    if not isinstance(requirement, str) or not requirement.strip():
        raise ValueError("requirement must be a non-empty string")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    last_workflow: dict[str, Any] | None = None
    last_errors: tuple[ValidationIssue, ...] = ()
    last_error: str | None = None
    feedback: str | None = None
    attempts = 0
    result: PipelineResult | None = None

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        yield {
            "type": "status",
            "stage": "generating",
            "attempt": attempt,
            "max_attempts": max_attempts,
        }
        try:
            if hasattr(agent, "generate_stream_events"):
                parts: list[str] = []
                for piece in agent.generate_stream_events(requirement.strip(), feedback=feedback):
                    if isinstance(piece, dict) and piece.get("type") == "thinking":
                        thinking_text = str(piece.get("text", ""))
                        if thinking_text:
                            yield {"type": "thinking", "content": thinking_text}
                        continue
                    text = piece.get("text", "") if isinstance(piece, dict) else str(piece)
                    if not text:
                        continue
                    parts.append(text)
                    yield {"type": "token", "content": text}
                candidate = extract_json_object("".join(parts))
            elif hasattr(agent, "generate_stream"):
                parts = []
                for piece in agent.generate_stream(requirement.strip(), feedback=feedback):
                    parts.append(piece)
                    yield {"type": "token", "content": piece}
                candidate = extract_json_object("".join(parts))
            else:
                candidate = agent.generate(requirement.strip(), feedback=feedback)
        except WorkflowParseError as exc:
            last_error = f"JSON parse failed: {exc}"
            feedback = (
                f"- 上一次输出不是合法 JSON 对象：{exc}。请只输出一个完整的 JSON 对象。"
            )
            continue

        if not isinstance(candidate, dict):
            last_error = "agent returned a non-object workflow"
            feedback = "- 上一次输出必须是 JSON 对象。"
            continue

        last_workflow = candidate
        yield {"type": "status", "stage": "validating", "attempt": attempt}
        validation = _validate_candidate(requirement.strip(), candidate)
        if validation.is_valid:
            result = PipelineResult(
                mode=agent.mode,
                attempts=attempts,
                workflow=candidate,
                is_valid=True,
                errors=(),
            )
            break

        last_errors = validation.errors
        last_error = None
        feedback = _feedback_from(validation.errors)

    if result is None:
        if last_workflow is None:
            result = PipelineResult(
                mode=agent.mode,
                attempts=attempts,
                workflow=None,
                is_valid=False,
                errors=(),
                error=last_error or "agent produced no workflow",
            )
        else:
            result = PipelineResult(
                mode=agent.mode,
                attempts=attempts,
                workflow=last_workflow,
                is_valid=False,
                errors=last_errors,
                error=last_error,
            )
    yield {"type": "result", "result": result}
