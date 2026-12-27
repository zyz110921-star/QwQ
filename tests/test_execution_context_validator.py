"""Unit tests for the proposed QwQ Execution Context contracts.

Run from the project root:

    python3 -m unittest discover -s tests -v

The tests prove the design decisions documented in
``docs/EXECUTION_CONTEXT_DESIGN.md``: node-ID indexing, one logical execution
per node with retry attempts, status consistency, execution ordering, and an
independently stored event log.
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.validators.execution_context_validator import (  # noqa: E402
    validate_execution_context,
    validate_execution_event_log,
)


def make_workflow() -> dict:
    return {
        "id": "wf_content",
        "name": "content_pipeline",
        "version": "0.2.0",
        "nodes": [
            {"id": "extract", "type": "llm", "name": "Extract"},
            {"id": "classify", "type": "condition", "name": "Classify"},
            {"id": "summarize", "type": "llm", "name": "Summarize"},
            {"id": "escalate", "type": "tool", "name": "Escalate"},
        ],
        "connections": [
            {"source": "extract", "target": "classify"},
            {"source": "classify", "target": "summarize", "label": "summary"},
            {"source": "classify", "target": "escalate", "label": "escalate"},
        ],
    }


def make_context() -> dict:
    return {
        "run_id": "run_001",
        "workflow_id": "wf_content",
        "workflow_version": "0.2.0",
        "status": "succeeded",
        "inputs": {"text": "raw content"},
        "outputs": {"summary": "final summary"},
        "started_at": "2026-01-01T10:00:00+08:00",
        "ended_at": "2026-01-01T10:00:08+08:00",
        "execution_order": ["extract", "classify", "summarize"],
        "node_results": {
            "extract": {
                "status": "succeeded",
                "inputs": {"text": "raw content"},
                "outputs": {"extracted_text": "extracted content"},
                "started_at": "2026-01-01T10:00:00+08:00",
                "ended_at": "2026-01-01T10:00:02+08:00",
                "attempts": [
                    {
                        "attempt": 1,
                        "status": "succeeded",
                        "started_at": "2026-01-01T10:00:00+08:00",
                        "ended_at": "2026-01-01T10:00:02+08:00",
                    }
                ],
            },
            "classify": {
                "status": "succeeded",
                "inputs": {"extracted_text": "extracted content"},
                "outputs": {"branch": "summary"},
                "branch_taken": "summary",
                "started_at": "2026-01-01T10:00:02+08:00",
                "ended_at": "2026-01-01T10:00:03+08:00",
                "attempts": [
                    {
                        "attempt": 1,
                        "status": "succeeded",
                        "started_at": "2026-01-01T10:00:02+08:00",
                        "ended_at": "2026-01-01T10:00:03+08:00",
                    }
                ],
            },
            "summarize": {
                "status": "succeeded",
                "inputs": {"extracted_text": "extracted content"},
                "outputs": {"summary": "final summary"},
                "started_at": "2026-01-01T10:00:03+08:00",
                "ended_at": "2026-01-01T10:00:08+08:00",
                "attempts": [
                    {
                        "attempt": 1,
                        "status": "failed",
                        "started_at": "2026-01-01T10:00:03+08:00",
                        "ended_at": "2026-01-01T10:00:05+08:00",
                        "error": {"code": "TIMEOUT", "message": "model request timed out"},
                    },
                    {
                        "attempt": 2,
                        "status": "succeeded",
                        "started_at": "2026-01-01T10:00:05+08:00",
                        "ended_at": "2026-01-01T10:00:08+08:00",
                    },
                ],
            },
            "escalate": {
                "status": "skipped",
                "skip_reason": "condition branch was not selected",
                "attempts": [],
            },
        },
    }


def make_event_log() -> dict:
    return {
        "run_id": "run_001",
        "events": [
            {
                "sequence": 1,
                "timestamp": "2026-01-01T10:00:00+08:00",
                "type": "node_started",
                "node_id": "extract",
            },
            {
                "sequence": 2,
                "timestamp": "2026-01-01T10:00:02+08:00",
                "type": "node_started",
                "node_id": "classify",
            },
            {
                "sequence": 3,
                "timestamp": "2026-01-01T10:00:03+08:00",
                "type": "node_started",
                "node_id": "summarize",
            },
            {
                "sequence": 4,
                "timestamp": "2026-01-01T10:00:03+08:00",
                "type": "attempt_started",
                "node_id": "summarize",
                "attempt": 1,
                "status": "running",
            },
            {
                "sequence": 5,
                "timestamp": "2026-01-01T10:00:05+08:00",
                "type": "attempt_finished",
                "node_id": "summarize",
                "attempt": 1,
                "status": "failed",
                "error": {"code": "TIMEOUT", "message": "model request timed out"},
            },
            {
                "sequence": 6,
                "timestamp": "2026-01-01T10:00:05+08:00",
                "type": "attempt_started",
                "node_id": "summarize",
                "attempt": 2,
                "status": "running",
            },
            {
                "sequence": 7,
                "timestamp": "2026-01-01T10:00:08+08:00",
                "type": "attempt_finished",
                "node_id": "summarize",
                "attempt": 2,
                "status": "succeeded",
            },
        ],
    }


class ExecutionContextValidatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = make_workflow()
        self.context = make_context()
        self.event_log = make_event_log()

    def assert_valid_context(self) -> None:
        result = validate_execution_context(self.context, self.workflow)
        self.assertEqual([], [issue.__dict__ for issue in result.errors])

    def assert_invalid_context(self, code: str, path: str) -> None:
        result = validate_execution_context(self.context, self.workflow)
        matches = [
            issue
            for issue in result.errors
            if issue.code == code and issue.path == path
        ]
        self.assertTrue(
            matches,
            f"expected {code} at {path}; got {[issue.__dict__ for issue in result.errors]}",
        )

    def assert_invalid_event_log(self, code: str, path: str) -> None:
        result = validate_execution_event_log(self.event_log, self.context)
        matches = [
            issue
            for issue in result.errors
            if issue.code == code and issue.path == path
        ]
        self.assertTrue(
            matches,
            f"expected {code} at {path}; got {[issue.__dict__ for issue in result.errors]}",
        )

    def test_valid_context_and_independent_event_log(self) -> None:
        self.assert_valid_context()
        result = validate_execution_event_log(self.event_log, self.context)
        self.assertEqual([], [issue.__dict__ for issue in result.errors])

    def test_node_results_are_indexed_by_workflow_node_id(self) -> None:
        del self.context["node_results"]["summarize"]
        self.context["node_results"]["other"] = {
            "status": "skipped",
            "skip_reason": "not needed",
            "attempts": [],
        }
        self.context["execution_order"] = ["extract", "classify"]

        self.assert_invalid_context("MISSING_NODE_RESULT", "/node_results")
        self.assert_invalid_context("UNKNOWN_NODE_RESULT", "/node_results/other")

    def test_every_node_status_is_enumerated(self) -> None:
        self.context["node_results"]["extract"]["status"] = "done"

        result = validate_execution_context(self.context, self.workflow)
        matches = [
            issue
            for issue in result.errors
            if issue.code == "SCHEMA_ENUM"
            and issue.path == "/node_results/extract/status"
        ]
        self.assertTrue(matches)

    def test_one_logical_execution_per_node_but_multiple_retry_attempts(self) -> None:
        summarize = self.context["node_results"]["summarize"]
        self.assertEqual(2, len(summarize["attempts"]))
        self.assert_valid_context()

        self.context["execution_order"].append("summarize")
        self.assert_invalid_context("DUPLICATE_LOGICAL_EXECUTION", "/execution_order/3")

    def test_attempt_numbers_must_be_consecutive(self) -> None:
        self.context["node_results"]["summarize"]["attempts"][1]["attempt"] = 3

        self.assert_invalid_context(
            "INVALID_ATTEMPT_SEQUENCE",
            "/node_results/summarize/attempts",
        )

    def test_node_status_must_match_final_attempt(self) -> None:
        self.context["node_results"]["summarize"]["status"] = "failed"
        self.context["node_results"]["summarize"]["error"] = {
            "code": "TIMEOUT",
            "message": "model request timed out",
        }

        self.assert_invalid_context(
            "NODE_STATUS_ATTEMPT_MISMATCH",
            "/node_results/summarize/attempts/1/status",
        )

    def test_skipped_node_requires_reason_and_no_attempts(self) -> None:
        del self.context["node_results"]["escalate"]["skip_reason"]

        self.assert_invalid_context(
            "MISSING_SKIP_REASON",
            "/node_results/escalate/skip_reason",
        )

    def test_condition_branch_must_match_workflow_label(self) -> None:
        self.context["node_results"]["classify"]["branch_taken"] = "unknown"

        self.assert_invalid_context(
            "UNKNOWN_BRANCH_TAKEN",
            "/node_results/classify/branch_taken",
        )

    def test_non_condition_node_cannot_record_branch(self) -> None:
        self.context["node_results"]["extract"]["branch_taken"] = "summary"

        self.assert_invalid_context(
            "UNEXPECTED_BRANCH_TAKEN",
            "/node_results/extract/branch_taken",
        )

    def test_execution_order_must_cover_started_nodes_once(self) -> None:
        self.context["execution_order"].remove("summarize")

        self.assert_invalid_context(
            "MISSING_EXECUTION_ORDER",
            "/node_results/summarize",
        )

    def test_failed_workflow_requires_failed_node_and_error(self) -> None:
        self.context["status"] = "failed"
        self.context["error"] = {"code": "NODE_FAILED", "message": "summarize failed"}
        self.context["node_results"]["summarize"]["status"] = "failed"
        self.context["node_results"]["summarize"]["error"] = {
            "code": "TIMEOUT",
            "message": "model request timed out",
        }
        self.context["node_results"]["summarize"]["attempts"] = [
            self.context["node_results"]["summarize"]["attempts"][0]
        ]

        result = validate_execution_context(self.context, self.workflow)
        self.assertEqual([], [issue.__dict__ for issue in result.errors])

        del self.context["error"]
        self.assert_invalid_context("MISSING_WORKFLOW_ERROR", "/error")

    def test_event_log_is_independent_but_reconciled_by_run_id(self) -> None:
        self.event_log["run_id"] = "another_run"

        self.assert_invalid_event_log("RUN_ID_MISMATCH", "/run_id")

    def test_event_log_sequence_is_explicit_and_consecutive(self) -> None:
        self.event_log["events"][2]["sequence"] = 9

        result = validate_execution_event_log(self.event_log, self.context)
        matches = [
            issue
            for issue in result.errors
            if issue.code == "INVALID_EVENT_SEQUENCE" and issue.path == "/events"
        ]
        self.assertTrue(matches)

    def test_event_log_reproduces_execution_order(self) -> None:
        node_started_events = [
            event for event in self.event_log["events"] if event["type"] == "node_started"
        ]
        node_started_events[1]["node_id"], node_started_events[2]["node_id"] = (
            node_started_events[2]["node_id"],
            node_started_events[1]["node_id"],
        )

        self.assert_invalid_event_log("EXECUTION_ORDER_MISMATCH", "/events")

    def test_event_log_rejects_second_logical_execution_for_same_node(self) -> None:
        self.event_log["events"].append(
            {
                "sequence": 8,
                "timestamp": "2026-01-01T10:00:09+08:00",
                "type": "node_started",
                "node_id": "summarize",
            }
        )

        result = validate_execution_event_log(self.event_log, self.context)
        codes = {issue.code for issue in result.errors}
        self.assertIn("DUPLICATE_LOGICAL_EXECUTION", codes)
        self.assertIn("EXECUTION_ORDER_MISMATCH", codes)

    def test_attempt_finish_requires_attempt_start(self) -> None:
        del self.event_log["events"][3]
        for index, event in enumerate(self.event_log["events"], start=1):
            event["sequence"] = index

        result = validate_execution_event_log(self.event_log, self.context)
        matches = [
            issue
            for issue in result.errors
            if issue.code == "ATTEMPT_FINISH_WITHOUT_START" and issue.path == "/events/3"
        ]
        self.assertTrue(matches)


if __name__ == "__main__":
    unittest.main()
