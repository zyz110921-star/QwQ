"""Validator for the proposed QwQ Execution Context and Event Log contracts.

The schemas live at ``src/schemas/execution_context.schema.json`` and
``src/schemas/execution_events.schema.json``. They enforce structure and
enums; this module adds the cross-field rules that the current JSON Schema
subset cannot express:

* ``node_results`` is indexed exactly by Workflow Definition node ID;
* a node has at most one logical execution per run, while retries are
  represented as multiple attempts under that node result;
* node status, attempts, timestamps, errors, branch labels, and skip reasons
  must be consistent;
* ``execution_order`` records the order in which logical node executions
  started;
* an event log can be stored separately and reconciled with a context by
  ``run_id``, node IDs, sequence numbers, and node-start order.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from src.validators.workflow_validator import (
    JsonObject,
    ValidationIssue,
    ValidationResult,
    load_schema,
    validate_json_document,
    validate_workflow,
)

__all__ = [
    "load_execution_context_schema",
    "load_execution_events_schema",
    "validate_execution_context",
    "validate_execution_event_log",
]

_VALIDATOR_DIR = Path(__file__).resolve().parent
_CONTEXT_SCHEMA_PATH = _VALIDATOR_DIR.parent / "schemas" / "execution_context.schema.json"
_EVENTS_SCHEMA_PATH = _VALIDATOR_DIR.parent / "schemas" / "execution_events.schema.json"

_TERMINAL_WORKFLOW_STATUSES = {"succeeded", "failed", "cancelled"}
_ACTIVE_NODE_STATUSES = {"running", "succeeded", "failed"}
_STARTED_NODE_STATUSES = {"running", "succeeded", "failed", "cancelled"}


def load_execution_context_schema() -> JsonObject:
    """Load the proposed Execution Context schema."""

    return load_schema(_CONTEXT_SCHEMA_PATH)


def load_execution_events_schema() -> JsonObject:
    """Load the proposed Execution Event Log schema."""

    return load_schema(_EVENTS_SCHEMA_PATH)


def validate_execution_context(
    context: Any,
    workflow: JsonObject | None = None,
    schema_path: str | Path | None = None,
) -> ValidationResult:
    """Validate one Execution Context snapshot.

    If ``workflow`` is supplied, it must already satisfy the Workflow IR
    contract. The context is then checked for exact node-ID coverage and
    condition-branch consistency. Schema errors short-circuit semantic checks.
    """

    schema = load_schema(schema_path or _CONTEXT_SCHEMA_PATH)
    schema_issues = validate_json_document(context, schema)
    if schema_issues:
        return ValidationResult(tuple(schema_issues))

    workflow_nodes: dict[str, JsonObject] = {}
    condition_labels: dict[str, set[str]] = {}
    if workflow is not None:
        workflow_result = validate_workflow(workflow)
        if not workflow_result.is_valid:
            return ValidationResult(
                (
                    ValidationIssue(
                        code="INVALID_WORKFLOW_REFERENCE",
                        path="/workflow_id",
                        message="workflow must satisfy the Workflow IR contract before cross-validation",
                    ),
                )
            )
        workflow_nodes = {node["id"]: node for node in workflow["nodes"]}
        for connection in workflow["connections"]:
            source = connection["source"]
            if workflow_nodes[source]["type"] == "condition":
                condition_labels.setdefault(source, set()).add(connection["label"])

    issues = _validate_context_semantics(context, workflow_nodes, condition_labels)
    return ValidationResult(tuple(_sort_issues(issues)))


def validate_execution_event_log(
    event_log: Any,
    context: JsonObject | None = None,
    schema_path: str | Path | None = None,
) -> ValidationResult:
    """Validate an append-only Execution Event Log.

    If ``context`` is supplied, the log must have the same ``run_id`` and its
    ``node_started`` events must reproduce ``context["execution_order"]``.
    """

    schema = load_schema(schema_path or _EVENTS_SCHEMA_PATH)
    schema_issues = validate_json_document(event_log, schema)
    if schema_issues:
        return ValidationResult(tuple(schema_issues))

    issues = _validate_event_log_semantics(event_log, context)
    return ValidationResult(tuple(_sort_issues(issues)))


def _validate_context_semantics(
    context: JsonObject,
    workflow_nodes: dict[str, JsonObject],
    condition_labels: dict[str, set[str]],
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    node_results: dict[str, JsonObject] = context["node_results"]
    execution_order: list[str] = context["execution_order"]

    _validate_timestamps(
        issues,
        context,
        "/",
        require_ended=context["status"] in _TERMINAL_WORKFLOW_STATUSES,
    )

    if context["status"] == "pending":
        if execution_order:
            issues.append(
                _issue(
                    "UNEXPECTED_EXECUTION_ORDER",
                    "/execution_order",
                    "a pending workflow cannot have started node executions",
                )
            )
        if "error" in context:
            issues.append(
                _issue(
                    "UNEXPECTED_WORKFLOW_ERROR",
                    "/error",
                    "a pending workflow cannot have a terminal error",
                )
            )
    elif context["status"] == "running" and "error" in context:
        issues.append(
            _issue(
                "UNEXPECTED_WORKFLOW_ERROR",
                "/error",
                "a running workflow cannot have a terminal error",
            )
        )
    elif context["status"] == "failed" and "error" not in context:
        issues.append(
            _issue(
                "MISSING_WORKFLOW_ERROR",
                "/error",
                "a failed workflow requires an error object",
            )
        )

    if workflow_nodes:
        expected_node_ids = set(workflow_nodes)
        actual_node_ids = set(node_results)
        for node_id in sorted(expected_node_ids - actual_node_ids):
            issues.append(
                _issue(
                    "MISSING_NODE_RESULT",
                    "/node_results",
                    f"missing result for workflow node {node_id!r}",
                )
            )
        for node_id in sorted(actual_node_ids - expected_node_ids):
            issues.append(
                _issue(
                    "UNKNOWN_NODE_RESULT",
                    _join("/node_results", node_id),
                    f"result references unknown workflow node {node_id!r}",
                )
            )

    seen_execution_ids: set[str] = set()
    for index, node_id in enumerate(execution_order):
        path = f"/execution_order/{index}"
        if node_id in seen_execution_ids:
            issues.append(
                _issue(
                    "DUPLICATE_LOGICAL_EXECUTION",
                    path,
                    f"node {node_id!r} appears more than once in execution_order",
                )
            )
        seen_execution_ids.add(node_id)
        if node_id not in node_results:
            issues.append(
                _issue(
                    "UNKNOWN_EXECUTION_ORDER_NODE",
                    path,
                    f"execution_order references unknown result node {node_id!r}",
                )
            )
        if workflow_nodes and node_id not in workflow_nodes:
            issues.append(
                _issue(
                    "UNKNOWN_WORKFLOW_NODE",
                    path,
                    f"execution_order references unknown workflow node {node_id!r}",
                )
            )

    started_node_ids: set[str] = set()
    for node_id, result in node_results.items():
        path = _join("/node_results", node_id)
        status = result["status"]
        attempts: list[JsonObject] = result["attempts"]

        if attempts:
            started_node_ids.add(node_id)

        _validate_node_status_fields(issues, result, path)
        _validate_attempts(issues, result, path)
        _validate_condition_result(
            issues,
            node_id,
            result,
            path,
            workflow_nodes,
            condition_labels,
        )

        if status in _ACTIVE_NODE_STATUSES and not attempts:
            issues.append(
                _issue(
                    "MISSING_ATTEMPT",
                    _join(path, "attempts"),
                    f"node status {status!r} requires at least one attempt",
                )
            )
        if status in {"pending", "skipped"} and attempts:
            issues.append(
                _issue(
                    "UNEXPECTED_ATTEMPT",
                    _join(path, "attempts"),
                    f"node status {status!r} cannot have attempts",
                )
            )

    for node_id in sorted(set(execution_order) - started_node_ids):
        issues.append(
            _issue(
                "EXECUTION_ORDER_WITHOUT_ATTEMPT",
                "/execution_order",
                f"node {node_id!r} is listed in execution_order but has no attempt",
            )
        )
    for node_id in sorted(started_node_ids - set(execution_order)):
        issues.append(
            _issue(
                "MISSING_EXECUTION_ORDER",
                _join("/node_results", node_id),
                f"node {node_id!r} has attempts but is missing from execution_order",
            )
        )

    node_statuses = {result["status"] for result in node_results.values()}
    if context["status"] == "succeeded":
        invalid_statuses = node_statuses - {"succeeded", "skipped"}
        if invalid_statuses:
            issues.append(
                _issue(
                    "INVALID_SUCCESS_NODE_STATUS",
                    "/node_results",
                    "a succeeded workflow can contain only succeeded or skipped nodes",
                )
            )
    elif context["status"] == "failed":
        if "failed" not in node_statuses:
            issues.append(
                _issue(
                    "MISSING_FAILED_NODE",
                    "/node_results",
                    "a failed workflow requires at least one failed node",
                )
            )
        if "running" in node_statuses:
            issues.append(
                _issue(
                    "RUNNING_NODE_IN_FAILED_WORKFLOW",
                    "/node_results",
                    "a failed workflow cannot contain a running node",
                )
            )

    return issues


def _validate_node_status_fields(
    issues: list[ValidationIssue],
    result: JsonObject,
    path: str,
) -> None:
    status = result["status"]
    has_started = "started_at" in result
    has_ended = "ended_at" in result

    if status == "pending":
        for field in ("started_at", "ended_at", "error", "branch_taken", "skip_reason"):
            if field in result:
                issues.append(
                    _issue(
                        "UNEXPECTED_NODE_FIELD",
                        _join(path, field),
                        f"a pending node cannot have {field}",
                    )
                )
    elif status == "running":
        if not has_started:
            issues.append(
                _issue("MISSING_NODE_STARTED_AT", _join(path, "started_at"), "a running node requires started_at")
            )
        if has_ended:
            issues.append(
                _issue("UNEXPECTED_NODE_ENDED_AT", _join(path, "ended_at"), "a running node cannot have ended_at")
            )
    elif status in {"succeeded", "failed", "cancelled"}:
        if not has_started:
            issues.append(
                _issue(
                    "MISSING_NODE_STARTED_AT",
                    _join(path, "started_at"),
                    f"a {status} node requires started_at",
                )
            )
        if not has_ended:
            issues.append(
                _issue(
                    "MISSING_NODE_ENDED_AT",
                    _join(path, "ended_at"),
                    f"a {status} node requires ended_at",
                )
            )
    elif status == "skipped":
        if has_started:
            issues.append(
                _issue("UNEXPECTED_NODE_STARTED_AT", _join(path, "started_at"), "a skipped node cannot have started_at")
            )
        if "skip_reason" not in result:
            issues.append(
                _issue("MISSING_SKIP_REASON", _join(path, "skip_reason"), "a skipped node requires skip_reason")
            )

    if status != "skipped" and "skip_reason" in result:
        issues.append(
            _issue("UNEXPECTED_SKIP_REASON", _join(path, "skip_reason"), "skip_reason is allowed only for skipped nodes")
        )
    if status == "failed" and "error" not in result:
        issues.append(_issue("MISSING_NODE_ERROR", _join(path, "error"), "a failed node requires an error object"))
    if status in {"pending", "running", "succeeded", "skipped"} and "error" in result:
        issues.append(
            _issue("UNEXPECTED_NODE_ERROR", _join(path, "error"), f"a {status} node cannot have an error object")
        )

    _validate_timestamps(issues, result, path, require_ended=status in {"succeeded", "failed", "cancelled"})


def _validate_attempts(
    issues: list[ValidationIssue],
    result: JsonObject,
    path: str,
) -> None:
    attempts: list[JsonObject] = result["attempts"]
    expected_numbers = list(range(1, len(attempts) + 1))
    actual_numbers = [attempt["attempt"] for attempt in attempts]
    if actual_numbers != expected_numbers:
        issues.append(
            _issue(
                "INVALID_ATTEMPT_SEQUENCE",
                _join(path, "attempts"),
                f"attempt numbers must be consecutive starting at 1; got {actual_numbers}",
            )
        )

    for index, attempt in enumerate(attempts):
        attempt_path = _join(_join(path, "attempts"), str(index))
        status = attempt["status"]
        is_last = index == len(attempts) - 1

        _validate_timestamps(
            issues,
            attempt,
            attempt_path,
            require_ended=status != "running",
        )
        if status == "running" and not is_last:
            issues.append(
                _issue(
                    "NON_FINAL_RUNNING_ATTEMPT",
                    _join(attempt_path, "status"),
                    "only the latest attempt may be running",
                )
            )
        if not is_last and status != "failed":
            issues.append(
                _issue(
                    "INVALID_RETRY_ATTEMPT_STATUS",
                    _join(attempt_path, "status"),
                    "only a failed attempt may be followed by another attempt",
                )
            )
        if status == "failed" and "error" not in attempt:
            issues.append(
                _issue(
                    "MISSING_ATTEMPT_ERROR",
                    _join(attempt_path, "error"),
                    "a failed attempt requires an error object",
                )
            )
        if status in {"running", "succeeded"} and "error" in attempt:
            issues.append(
                _issue(
                    "UNEXPECTED_ATTEMPT_ERROR",
                    _join(attempt_path, "error"),
                    f"a {status} attempt cannot have an error object",
                )
            )

    if not attempts:
        return

    final_status = attempts[-1]["status"]
    expected_by_node_status = {
        "running": "running",
        "succeeded": "succeeded",
        "failed": "failed",
        "cancelled": "cancelled",
    }
    expected = expected_by_node_status.get(result["status"])
    if expected is not None and final_status != expected:
        issues.append(
            _issue(
                "NODE_STATUS_ATTEMPT_MISMATCH",
                _join(
                    _join(_join(path, "attempts"), str(len(attempts) - 1)),
                    "status",
                ),
                f"node status {result['status']!r} requires final attempt status {expected!r}",
            )
        )


def _validate_condition_result(
    issues: list[ValidationIssue],
    node_id: str,
    result: JsonObject,
    path: str,
    workflow_nodes: dict[str, JsonObject],
    condition_labels: dict[str, set[str]],
) -> None:
    branch_taken = result.get("branch_taken")
    node = workflow_nodes.get(node_id)

    if node is None:
        if branch_taken is not None and result["status"] != "succeeded":
            issues.append(
                _issue(
                    "UNEXPECTED_BRANCH_TAKEN",
                    _join(path, "branch_taken"),
                    "branch_taken is allowed only for a succeeded condition node",
                )
            )
        return

    if node["type"] != "condition":
        if branch_taken is not None:
            issues.append(
                _issue(
                    "UNEXPECTED_BRANCH_TAKEN",
                    _join(path, "branch_taken"),
                    "only a condition node may record branch_taken",
                )
            )
        return

    labels = condition_labels.get(node_id, set())
    if result["status"] == "succeeded" and labels:
        if branch_taken is None:
            issues.append(
                _issue(
                    "MISSING_BRANCH_TAKEN",
                    _join(path, "branch_taken"),
                    "a succeeded condition node requires branch_taken",
                )
            )
        elif branch_taken not in labels:
            issues.append(
                _issue(
                    "UNKNOWN_BRANCH_TAKEN",
                    _join(path, "branch_taken"),
                    f"branch_taken must be one of {sorted(labels)}",
                )
            )
    elif branch_taken is not None:
        issues.append(
            _issue(
                "UNEXPECTED_BRANCH_TAKEN",
                _join(path, "branch_taken"),
                "branch_taken requires a succeeded condition node with outgoing branches",
            )
        )


def _validate_event_log_semantics(
    event_log: JsonObject,
    context: JsonObject | None,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    events: list[JsonObject] = event_log["events"]

    expected_sequences = list(range(1, len(events) + 1))
    actual_sequences = [event["sequence"] for event in events]
    if actual_sequences != expected_sequences:
        issues.append(
            _issue(
                "INVALID_EVENT_SEQUENCE",
                "/events",
                f"event sequence values must be consecutive starting at 1; got {actual_sequences}",
            )
        )

    previous_timestamp: datetime | None = None
    node_started_order: list[str] = []
    seen_node_starts: set[str] = set()
    seen_attempt_starts: set[tuple[str, int]] = set()
    seen_attempt_finishes: set[tuple[str, int]] = set()

    for index, event in enumerate(events):
        path = f"/events/{index}"
        timestamp = _parse_timestamp(event["timestamp"])
        if timestamp is None:
            issues.append(
                _issue(
                    "INVALID_TIMESTAMP",
                    _join(path, "timestamp"),
                    "timestamp must be an ISO 8601 datetime with an explicit timezone",
                )
            )
        elif previous_timestamp is not None and timestamp < previous_timestamp:
            issues.append(
                _issue(
                    "EVENT_TIMESTAMP_REGRESSION",
                    _join(path, "timestamp"),
                    "event timestamps must be non-decreasing in sequence order",
                )
            )
        if timestamp is not None:
            previous_timestamp = timestamp

        event_type = event["type"]
        node_id = event.get("node_id")
        attempt = event.get("attempt")
        status = event.get("status")

        if event_type.startswith("workflow_"):
            for field, value in (("node_id", node_id), ("attempt", attempt)):
                if value is not None:
                    issues.append(
                        _issue(
                            "UNEXPECTED_EVENT_FIELD",
                            _join(path, field),
                            f"a {event_type} event cannot have {field}",
                        )
                    )
        elif node_id is None:
            issues.append(
                _issue("MISSING_EVENT_NODE_ID", _join(path, "node_id"), f"a {event_type} event requires node_id")
            )

        if event_type.startswith("attempt_"):
            if attempt is None:
                issues.append(
                    _issue("MISSING_EVENT_ATTEMPT", _join(path, "attempt"), f"a {event_type} event requires attempt")
                )
        elif attempt is not None:
            issues.append(
                _issue(
                    "UNEXPECTED_EVENT_ATTEMPT",
                    _join(path, "attempt"),
                    f"a {event_type} event cannot have attempt",
                )
            )

        if event_type in {"workflow_finished", "node_finished", "attempt_finished"}:
            if status is None:
                issues.append(
                    _issue("MISSING_EVENT_STATUS", _join(path, "status"), f"a {event_type} event requires status")
                )
            elif status == "running":
                issues.append(
                    _issue(
                        "INVALID_EVENT_STATUS",
                        _join(path, "status"),
                        f"a {event_type} event cannot finish with status 'running'",
                    )
                )
        elif status is not None and event_type != "attempt_started":
            issues.append(
                _issue(
                    "UNEXPECTED_EVENT_STATUS",
                    _join(path, "status"),
                    f"a {event_type} event cannot have status",
                )
            )

        if event_type == "attempt_started" and status not in {None, "running"}:
            issues.append(
                _issue(
                    "INVALID_EVENT_STATUS",
                    _join(path, "status"),
                    "an attempt_started event may only omit status or use 'running'",
                )
            )
        if status == "failed" and "error" not in event:
            issues.append(
                _issue("MISSING_EVENT_ERROR", _join(path, "error"), "a failed event requires an error object")
            )
        if status in {None, "running", "succeeded"} and "error" in event:
            issues.append(
                _issue("UNEXPECTED_EVENT_ERROR", _join(path, "error"), "only a failed or cancelled event may carry an error")
            )

        if event_type == "node_started" and node_id is not None:
            if node_id in seen_node_starts:
                issues.append(
                    _issue(
                        "DUPLICATE_LOGICAL_EXECUTION",
                        path,
                        f"node {node_id!r} has more than one node_started event",
                    )
                )
            seen_node_starts.add(node_id)
            node_started_order.append(node_id)

        if node_id is not None and attempt is not None:
            key = (node_id, attempt)
            if event_type == "attempt_started":
                if key in seen_attempt_starts:
                    issues.append(
                        _issue(
                            "DUPLICATE_ATTEMPT_STARTED",
                            path,
                            f"attempt {attempt} for node {node_id!r} started more than once",
                        )
                    )
                seen_attempt_starts.add(key)
            elif event_type == "attempt_finished":
                if key not in seen_attempt_starts:
                    issues.append(
                        _issue(
                            "ATTEMPT_FINISH_WITHOUT_START",
                            path,
                            f"attempt {attempt} for node {node_id!r} finished before it started",
                        )
                    )
                if key in seen_attempt_finishes:
                    issues.append(
                        _issue(
                            "DUPLICATE_ATTEMPT_FINISHED",
                            path,
                            f"attempt {attempt} for node {node_id!r} finished more than once",
                        )
                    )
                seen_attempt_finishes.add(key)

    if context is not None:
        if event_log["run_id"] != context["run_id"]:
            issues.append(
                _issue(
                    "RUN_ID_MISMATCH",
                    "/run_id",
                    "event log run_id must match the Execution Context run_id",
                )
            )
        context_node_ids = set(context["node_results"])
        for index, event in enumerate(events):
            node_id = event.get("node_id")
            if node_id is not None and node_id not in context_node_ids:
                issues.append(
                    _issue(
                        "UNKNOWN_EVENT_NODE",
                        f"/events/{index}/node_id",
                        f"event references unknown context node {node_id!r}",
                    )
                )
        if node_started_order != context["execution_order"]:
            issues.append(
                _issue(
                    "EXECUTION_ORDER_MISMATCH",
                    "/events",
                    "node_started events must appear in the same order as context execution_order",
                )
            )

    return issues


def _validate_timestamps(
    issues: list[ValidationIssue],
    record: JsonObject,
    path: str,
    require_ended: bool,
) -> None:
    started = record.get("started_at")
    ended = record.get("ended_at")

    started_dt = _parse_timestamp(started) if started is not None else None
    ended_dt = _parse_timestamp(ended) if ended is not None else None

    if started is not None and started_dt is None:
        issues.append(
            _issue(
                "INVALID_TIMESTAMP",
                _join(path, "started_at"),
                "started_at must be an ISO 8601 datetime with an explicit timezone",
            )
        )
    if ended is not None and ended_dt is None:
        issues.append(
            _issue(
                "INVALID_TIMESTAMP",
                _join(path, "ended_at"),
                "ended_at must be an ISO 8601 datetime with an explicit timezone",
            )
        )
    if require_ended and ended is None:
        issues.append(
            _issue("MISSING_ENDED_AT", _join(path, "ended_at"), "a terminal status requires ended_at")
        )
    if not require_ended and ended is not None:
        issues.append(
            _issue("UNEXPECTED_ENDED_AT", _join(path, "ended_at"), "a non-terminal status cannot have ended_at")
        )
    if started_dt is not None and ended_dt is not None and ended_dt < started_dt:
        issues.append(
            _issue("TIMESTAMP_ORDER", _join(path, "ended_at"), "ended_at must be greater than or equal to started_at")
        )


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _issue(code: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(code=code, path=path, message=message)


def _join(path: str, token: str) -> str:
    escaped = str(token).replace("~", "~0").replace("/", "~1")
    return f"{path.rstrip('/')}/{escaped}" if path != "/" else f"/{escaped}"


def _sort_issues(issues: list[ValidationIssue]) -> list[ValidationIssue]:
    return sorted(issues, key=lambda issue: (issue.path, issue.code))
