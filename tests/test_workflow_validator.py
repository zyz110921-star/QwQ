"""Unit tests for the minimal QwQ Workflow IR validator.

Run from the project root:

    python3 -m unittest discover -s tests -v

or directly:

    python3 tests/test_workflow_validator.py

The tests use only the standard library and do not read or write project files.
Expectations come from ``src/schemas/workflow.schema.json`` and
``docs/WORKFLOW_IR_GUIDE.md``, not from the implementation.
"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.validators.workflow_validator import (  # noqa: E402
    ValidationIssue,
    ValidationResult,
    validate_workflow,
)


def make_valid_workflow() -> dict:
    return {
        "id": "wf_demo",
        "name": "demo",
        "version": "0.1.0",
        "nodes": [
            {"id": "n1", "type": "llm", "name": "Extract", "config": {}},
            {"id": "n2", "type": "transform", "name": "Format", "config": {}},
        ],
        "connections": [{"source": "n1", "target": "n2"}],
    }


class WorkflowValidatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.valid_workflow = make_valid_workflow()

    # -- helpers ---------------------------------------------------------

    def assert_valid(self, workflow) -> None:
        result = validate_workflow(workflow)
        self.assertIsInstance(result, ValidationResult)
        self.assertTrue(result.is_valid, msg=f"expected valid, got: {result.errors}")
        self.assertEqual(result.errors, ())

    def assert_invalid(
        self,
        workflow,
        code: str,
        path: str | None = None,
    ) -> ValidationResult:
        result = validate_workflow(workflow)
        self.assertIsInstance(result, ValidationResult)
        self.assertFalse(result.is_valid, msg=f"expected invalid with {code}, got valid")

        codes = [issue.code for issue in result.errors]
        self.assertIn(code, codes, msg=f"expected {code} in {codes}; issues={result.errors}")

        if path is not None:
            paths = [issue.path for issue in result.errors]
            self.assertIn(
                path,
                paths,
                msg=f"expected path {path} in {paths}; issues={result.errors}",
            )

        for issue in result.errors:
            self.assertIsInstance(issue, ValidationIssue)
        return result

    # -- positive cases --------------------------------------------------

    def test_valid_workflow(self) -> None:
        self.assert_valid(self.valid_workflow)

    def test_optional_node_comment_is_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["comment"] = "调用模型提取关键信息，供下游格式化。"
        self.assert_valid(workflow)

    def test_node_comment_wrong_type_is_rejected(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["comment"] = 123
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/nodes/0/comment")

    def test_single_node_workflow_is_valid(self) -> None:
        workflow = {
            "id": "wf_single",
            "name": "single",
            "version": "0.1.0",
            "nodes": [{"id": "n1", "type": "llm", "name": "Only"}],
            "connections": [],
        }
        self.assert_valid(workflow)

    def test_multiple_entry_nodes_in_one_component_are_valid(self) -> None:
        # Current assumption: multiple roots are allowed as long as the graph
        # is weakly connected. Revisit when the IR contract defines entry rules.
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "n3", "type": "llm", "name": "Other entry"})
        workflow["connections"].append({"source": "n3", "target": "n2"})
        self.assert_valid(workflow)

    def test_all_node_types_are_accepted(self) -> None:
        workflow = {
            "id": "wf_types",
            "name": "types",
            "version": "0.1.0",
            "nodes": [
                {"id": "a", "type": "llm", "name": "A"},
                {"id": "b", "type": "tool", "name": "B"},
                {"id": "c", "type": "condition", "name": "C"},
                {"id": "d", "type": "transform", "name": "D"},
                {"id": "e", "type": "validation", "name": "E"},
            ],
            "connections": [
                {"source": "a", "target": "b"},
                {"source": "b", "target": "c"},
                {"source": "c", "target": "d", "label": "ok"},
                {"source": "d", "target": "e"},
            ],
        }
        self.assert_valid(workflow)

    def test_validation_is_pure_and_deterministic(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["target"] = "n3"
        snapshot = copy.deepcopy(workflow)

        first = validate_workflow(workflow)
        second = validate_workflow(workflow)

        self.assertEqual(workflow, snapshot, msg="validator must not mutate its input")
        self.assertEqual(first.errors, second.errors)

    # -- missing required fields ----------------------------------------

    def test_missing_connections_field(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        del workflow["connections"]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/connections")

    def test_missing_nodes_field(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        del workflow["nodes"]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/nodes")

    def test_missing_node_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        del workflow["nodes"][1]["name"]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/nodes/1/name")

    def test_missing_node_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        del workflow["nodes"][0]["type"]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/nodes/0/type")

    def test_missing_version(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        del workflow["version"]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/version")

    # -- semantic cases --------------------------------------------------

    def test_duplicate_node_id(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "n1", "type": "llm", "name": "Duplicate"})
        self.assert_invalid(workflow, "DUPLICATE_NODE_ID", "/nodes/2/id")

    def test_connection_target_unknown(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["target"] = "n3"
        self.assert_invalid(workflow, "UNKNOWN_CONNECTION_TARGET", "/connections/0/target")

    def test_connection_source_unknown(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["source"] = "n0"
        self.assert_invalid(workflow, "UNKNOWN_CONNECTION_SOURCE", "/connections/0/source")

    def test_empty_node_id(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "", "type": "llm", "name": "Empty"})
        self.assert_invalid(workflow, "SCHEMA_MIN_LENGTH", "/nodes/2/id")

    def test_empty_connection_endpoint(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["source"] = ""
        self.assert_invalid(
            workflow,
            "SCHEMA_MIN_LENGTH",
            "/connections/0/source",
        )

    def test_self_loop(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["target"] = "n1"
        self.assert_invalid(workflow, "SELF_LOOP", "/connections/0")

    def test_cycle(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"].append({"source": "n2", "target": "n1"})
        self.assert_invalid(workflow, "CYCLE_DETECTED", "/connections")

    def test_disconnected_graph(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].extend(
            [
                {"id": "n3", "type": "llm", "name": "Other start"},
                {"id": "n4", "type": "transform", "name": "Other end"},
            ]
        )
        workflow["connections"].append({"source": "n3", "target": "n4"})
        self.assert_invalid(workflow, "DISCONNECTED_GRAPH", "/nodes/2")

    def test_two_nodes_without_connections(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"] = []
        self.assert_invalid(workflow, "DISCONNECTED_GRAPH", "/nodes/1")

    def test_duplicate_connections_are_allowed(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"].append(copy.deepcopy(workflow["connections"][0]))
        self.assert_valid(workflow)

    # -- type errors -----------------------------------------------------

    def test_connection_source_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["source"] = 123
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/connections/0/source")

    def test_connection_target_null(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["target"] = None
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/connections/0/target")

    def test_nodes_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"] = {}
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/nodes")

    def test_connections_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"] = "n1->n2"
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/connections")

    def test_config_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["config"] = []
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/nodes/0/config")

    def test_node_item_not_object(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0] = "n1"
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/nodes/0")

    def test_connection_item_not_object(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0] = "n1->n2"
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/connections/0")

    def test_workflow_not_object(self) -> None:
        self.assert_invalid([], "SCHEMA_TYPE", "/")

    # -- other boundaries ------------------------------------------------

    def test_empty_workflow(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"] = []
        self.assert_invalid(workflow, "SCHEMA_MIN_ITEMS", "/nodes")

    def test_unknown_node_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["type"] = "http"
        self.assert_invalid(workflow, "SCHEMA_ENUM", "/nodes/0/type")

    def test_extra_top_level_field(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["unknown_field"] = 1
        self.assert_invalid(
            workflow,
            "SCHEMA_ADDITIONAL_PROPERTY",
            "/unknown_field",
        )

    def test_architecture_fields_are_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [
            {"name": "topic", "type": "string", "required": True}
        ]
        workflow["output_schema"] = [{"name": "result", "type": "string"}]
        workflow["error_handling"] = {"strategy": "fail_fast", "max_retries": 0}
        self.assert_valid(workflow)

    def test_guide_full_example_is_valid(self) -> None:
        workflow = {
            "id": "wf_content",
            "name": "content_pipeline",
            "version": "0.1.0",
            "description": "Draft, check, revise, and publish content.",
            "input_schema": [
                {"name": "topic", "type": "string", "required": True}
            ],
            "output_schema": [{"name": "article", "type": "string"}],
            "error_handling": {"strategy": "retry_then_fail", "max_retries": 2},
            "nodes": [
                {"id": "draft", "type": "llm", "name": "Draft"},
                {"id": "check", "type": "condition", "name": "Quality check"},
                {"id": "publish", "type": "tool", "name": "Publish"},
                {"id": "revise", "type": "llm", "name": "Revise"},
            ],
            "connections": [
                {"source": "draft", "target": "check"},
                {"source": "check", "target": "publish", "label": "pass"},
                {"source": "check", "target": "revise", "label": "fail"},
                {"source": "revise", "target": "publish"},
            ],
        }
        self.assert_valid(workflow)

    # -- input_schema / output_schema (interface contract) -----------------

    def test_valid_input_schema_and_output_schema(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [
            {
                "name": "topic",
                "type": "string",
                "required": True,
                "description": "Topic to process",
            },
            {"name": "style", "type": "string"},
        ]
        workflow["output_schema"] = [
            {"name": "result", "type": "string", "description": "Final text"},
        ]
        self.assert_valid(workflow)

    def test_duplicate_input_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"name": "topic"}, {"name": "topic"}]
        self.assert_invalid(workflow, "DUPLICATE_INPUT_NAME", "/input_schema/1/name")

    def test_duplicate_output_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["output_schema"] = [{"name": "result"}, {"name": "result"}]
        self.assert_invalid(workflow, "DUPLICATE_OUTPUT_NAME", "/output_schema/1/name")

    def test_input_missing_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"type": "string"}]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/input_schema/0/name")

    def test_input_required_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"name": "topic", "required": "yes"}]
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/input_schema/0/required")

    def test_input_schema_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = {}
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/input_schema")

    def test_output_schema_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["output_schema"] = "result"
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/output_schema")

    def test_empty_input_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"name": ""}]
        self.assert_invalid(workflow, "SCHEMA_MIN_LENGTH", "/input_schema/0/name")

    def test_output_missing_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["output_schema"] = [{"type": "string"}]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/output_schema/0/name")

    def test_empty_output_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["output_schema"] = [{"name": ""}]
        self.assert_invalid(workflow, "SCHEMA_MIN_LENGTH", "/output_schema/0/name")

    def test_empty_input_schema_and_output_schema_are_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = []
        workflow["output_schema"] = []
        self.assert_valid(workflow)

    def test_input_and_output_can_share_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"name": "value"}]
        workflow["output_schema"] = [{"name": "value"}]
        self.assert_valid(workflow)

    def test_input_type_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"name": "topic", "type": 123}]
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/input_schema/0/type")

    def test_output_extra_field(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["output_schema"] = [{"name": "result", "required": True}]
        self.assert_invalid(
            workflow,
            "SCHEMA_ADDITIONAL_PROPERTY",
            "/output_schema/0/required",
        )

    # -- runtime data is not part of the Workflow Definition ---------------

    def test_runtime_inputs_are_rejected_in_definition(self) -> None:
        # ADR-002: `inputs` is runtime data in the Execution Context. It must
        # not appear in the Workflow Definition, so the Schema rejects it.
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["inputs"] = {"topic": "some topic"}
        self.assert_invalid(
            workflow,
            "SCHEMA_ADDITIONAL_PROPERTY",
            "/inputs",
        )

    def test_runtime_outputs_are_rejected_in_definition(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["outputs"] = {"article": "some text"}
        self.assert_invalid(
            workflow,
            "SCHEMA_ADDITIONAL_PROPERTY",
            "/outputs",
        )

    # -- node-level input_schema / output_schema (per-node protocol) ---------

    def test_node_input_schema_and_output_schema_are_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["input_schema"] = [
            {"name": "raw", "type": "string", "required": True}
        ]
        workflow["nodes"][0]["output_schema"] = [{"name": "clean", "type": "string"}]
        self.assert_valid(workflow)

    def test_node_duplicate_input_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["input_schema"] = [{"name": "x"}, {"name": "x"}]
        self.assert_invalid(workflow, "DUPLICATE_INPUT_NAME", "/nodes/0/input_schema/1/name")

    def test_node_duplicate_output_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][1]["output_schema"] = [{"name": "y"}, {"name": "y"}]
        self.assert_invalid(workflow, "DUPLICATE_OUTPUT_NAME", "/nodes/1/output_schema/1/name")

    def test_node_input_schema_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["input_schema"] = {}
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/nodes/0/input_schema")

    def test_node_input_item_missing_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["input_schema"] = [{"type": "string"}]
        self.assert_invalid(workflow, "SCHEMA_REQUIRED", "/nodes/0/input_schema/0/name")

    def test_node_output_item_extra_field(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["output_schema"] = [{"name": "y", "required": True}]
        self.assert_invalid(
            workflow,
            "SCHEMA_ADDITIONAL_PROPERTY",
            "/nodes/0/output_schema/0/required",
        )

    def test_node_runtime_inputs_are_rejected(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["inputs"] = {"raw": "data"}
        self.assert_invalid(workflow, "SCHEMA_ADDITIONAL_PROPERTY", "/nodes/0/inputs")

    def test_node_and_workflow_schemas_are_independent_namespaces(self) -> None:
        # The workflow level and each node level are independent namespaces:
        # the same port name may appear at multiple levels without conflict.
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["input_schema"] = [{"name": "topic"}]
        workflow["nodes"][0]["input_schema"] = [{"name": "topic"}]
        workflow["nodes"][1]["input_schema"] = [{"name": "topic"}]
        self.assert_valid(workflow)

    # -- error handling (scheme B: retry-then-fail) -------------------------

    def test_valid_error_handling(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "retry_then_fail", "max_retries": 2}
        self.assert_valid(workflow)

    def test_error_handling_retry_then_fail_without_max_retries_is_valid(self) -> None:
        # max_retries is optional; the declared default is 3 (applied by the
        # execution layer, not injected by validation).
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "retry_then_fail"}
        self.assert_valid(workflow)

    def test_error_handling_fail_fast_without_max_retries_is_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "fail_fast"}
        self.assert_valid(workflow)

    def test_error_handling_zero_max_retries_is_valid(self) -> None:
        # Boundary: zero retries is a valid explicit choice.
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "retry_then_fail", "max_retries": 0}
        self.assert_valid(workflow)

    def test_error_handling_unknown_strategy_is_rejected(self) -> None:
        # "retry" was valid in the previous free-form contract; the enum now
        # rejects it in favor of "retry_then_fail".
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "retry", "max_retries": 2}
        self.assert_invalid(workflow, "SCHEMA_ENUM", "/error_handling/strategy")

    def test_error_handling_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = []
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/error_handling")

    def test_error_handling_missing_strategy(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"max_retries": 2}
        self.assert_invalid(
            workflow,
            "SCHEMA_REQUIRED",
            "/error_handling/strategy",
        )

    def test_error_handling_negative_max_retries(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "retry_then_fail", "max_retries": -1}
        self.assert_invalid(
            workflow,
            "SCHEMA_MINIMUM",
            "/error_handling/max_retries",
        )

    def test_error_handling_max_retries_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "retry_then_fail", "max_retries": "2"}
        self.assert_invalid(
            workflow,
            "SCHEMA_TYPE",
            "/error_handling/max_retries",
        )

    def test_error_handling_extra_field(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": "fail_fast", "fallback": "n1"}
        self.assert_invalid(
            workflow,
            "SCHEMA_ADDITIONAL_PROPERTY",
            "/error_handling/fallback",
        )

    def test_error_handling_empty_strategy(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": ""}
        self.assert_invalid(
            workflow,
            "SCHEMA_ENUM",
            "/error_handling/strategy",
        )

    def test_error_handling_strategy_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["error_handling"] = {"strategy": 123}
        self.assert_invalid(
            workflow,
            "SCHEMA_TYPE",
            "/error_handling/strategy",
        )

    # -- condition branches ------------------------------------------------

    def test_condition_two_labeled_branches_are_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "c", "type": "condition", "name": "Check"})
        workflow["connections"].extend(
            [
                {"source": "c", "target": "n1", "label": "true"},
                {"source": "c", "target": "n2", "label": "false"},
            ]
        )
        self.assert_valid(workflow)

    def test_condition_two_unlabeled_branches_are_invalid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "c", "type": "condition", "name": "Check"})
        workflow["connections"].extend(
            [
                {"source": "c", "target": "n1"},
                {"source": "c", "target": "n2"},
            ]
        )
        self.assert_invalid(
            workflow,
            "MISSING_BRANCH_LABEL",
            "/connections/1/label",
        )

    def test_condition_duplicate_branch_labels_are_invalid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "c", "type": "condition", "name": "Check"})
        workflow["connections"].extend(
            [
                {"source": "c", "target": "n1", "label": "same"},
                {"source": "c", "target": "n2", "label": "same"},
            ]
        )
        self.assert_invalid(
            workflow,
            "DUPLICATE_BRANCH_LABEL",
            "/connections/2/label",
        )

    def test_condition_single_branch_without_label_is_invalid(self) -> None:
        # ADR-001 rule 1: every condition outgoing edge needs a non-empty label,
        # even when the condition has only one outgoing edge.
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "c", "type": "condition", "name": "Check"})
        workflow["connections"].append({"source": "c", "target": "n1"})
        self.assert_invalid(
            workflow,
            "MISSING_BRANCH_LABEL",
            "/connections/1/label",
        )

    def test_condition_single_branch_with_label_is_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "c", "type": "condition", "name": "Check"})
        workflow["connections"].append({"source": "c", "target": "n1", "label": "yes"})
        self.assert_valid(workflow)

    def test_different_conditions_may_reuse_label(self) -> None:
        # ADR-001 rule 3: labels only need to be unique within one condition
        # node. Two different conditions may both use "true"/"false".
        workflow = {
            "id": "wf_reuse",
            "name": "reuse",
            "version": "0.1.0",
            "nodes": [
                {"id": "n1", "type": "llm", "name": "Start"},
                {"id": "c1", "type": "condition", "name": "Check 1"},
                {"id": "c2", "type": "condition", "name": "Check 2"},
                {"id": "t1", "type": "transform", "name": "Branch A"},
                {"id": "t2", "type": "transform", "name": "Branch B"},
            ],
            "connections": [
                {"source": "n1", "target": "c1"},
                {"source": "c1", "target": "c2", "label": "true"},
                {"source": "c1", "target": "t1", "label": "false"},
                {"source": "c2", "target": "t2", "label": "true"},
                {"source": "c2", "target": "t1", "label": "false"},
            ],
        }
        self.assert_valid(workflow)

    def test_condition_without_outgoing_edges_is_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "c", "type": "condition", "name": "Check"})
        workflow["connections"].append({"source": "n1", "target": "c"})
        self.assert_valid(workflow)

    def test_non_condition_fanout_without_labels_is_valid(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"].append({"id": "n3", "type": "transform", "name": "Other"})
        workflow["connections"].append({"source": "n1", "target": "n3"})
        self.assert_valid(workflow)

    def test_connection_label_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["label"] = 123
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/connections/0/label")

    def test_empty_branch_label(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["connections"][0]["label"] = ""
        self.assert_invalid(
            workflow,
            "SCHEMA_MIN_LENGTH",
            "/connections/0/label",
        )

    # -- schema tightening -------------------------------------------------

    def test_empty_node_name(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["nodes"][0]["name"] = ""
        self.assert_invalid(workflow, "SCHEMA_MIN_LENGTH", "/nodes/0/name")

    def test_empty_version(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["version"] = ""
        self.assert_invalid(workflow, "SCHEMA_MIN_LENGTH", "/version")

    def test_version_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["version"] = 1
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/version")

    def test_description_wrong_type(self) -> None:
        workflow = copy.deepcopy(self.valid_workflow)
        workflow["description"] = 123
        self.assert_invalid(workflow, "SCHEMA_TYPE", "/description")


if __name__ == "__main__":
    unittest.main(verbosity=2)
