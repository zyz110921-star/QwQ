"""Minimal, standard-library-only validator for the QwQ Workflow IR.

The canonical schema lives at ``src/schemas/workflow.schema.json``.  This
module implements the small subset of JSON Schema 2020-12 that the schema
actually uses, plus the semantic rules required by ``docs/ARCHITECTURE.md``
and documented in ``docs/WORKFLOW_IR_GUIDE.md``:

* unique node identifiers;
* unique input_schema/output_schema declaration names, both at workflow level
  and within each node;
* connection endpoints must reference existing nodes;
* every outgoing edge from a condition node needs a non-empty label; labels
  must be unique among that condition node's outgoing edges (ADR-001);
* no self-loops;
* no cycles (the current IR has no loop construct);
* the workflow graph must be weakly connected.

Structural constraints (required fields, types, enums, non-empty strings,
additional properties) are enforced by the Schema.  Empty-string checks are
therefore not repeated here.

The module deliberately has no third-party dependencies.  If the schema starts
using a keyword that is not implemented here, :func:`load_schema` raises
``ValueError`` instead of silently ignoring the constraint.

Assumptions that are not yet fixed by the architecture documents:

* the IR is a DAG;
* a workflow may have multiple entry nodes as long as the graph is weakly
  connected;
* a single-node workflow with no connections is valid;
* duplicate connections are allowed;
* every outgoing edge from a condition node requires a non-empty label
  (ADR-001); a condition node with no outgoing edges is valid.

The graph assumptions are covered by the test suite and documented in the IR
Guide. The condition-label rule is fixed by ADR-001.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = [
    "ValidationIssue",
    "ValidationResult",
    "load_schema",
    "validate_json_document",
    "validate_workflow",
]

JsonObject = dict[str, Any]

# Keywords used by src/schemas/workflow.schema.json (plus harmless annotations).
# Anything else fails loudly in load_schema() so a schema change cannot be
# silently ignored by this validator.
_SUPPORTED_KEYWORDS = frozenset(
    {
        "$schema",
        "$id",
        "$comment",
        "title",
        "description",
        "type",
        "required",
        "properties",
        "additionalProperties",
        "items",
        "minItems",
        "minLength",
        "minimum",
        "enum",
        "$defs",
        "$ref",
        "default",
        "examples",
    }
)

# Prefer src/schemas/ (the intended location), then fall back to the current
# docs/schemas/ location.  Do not duplicate the schema file.
_SCHEMA_CANDIDATES = (
    Path(__file__).resolve().parents[1] / "schemas" / "workflow.schema.json",
    Path(__file__).resolve().parents[1] / "schemas" / "work.schemas.json",
    Path(__file__).resolve().parents[2] / "docs" / "schemas" / "work.schemas.json",
)


@dataclass(frozen=True)
class ValidationIssue:
    """A single validation problem.

    ``path`` is a JSON Pointer such as ``/nodes/1/id``.  It is stable enough for
    tests and for a future repair loop; ``message`` is for humans.
    """

    code: str
    path: str
    message: str


@dataclass(frozen=True)
class ValidationResult:
    """Result of :func:`validate_workflow`.

    ``errors`` is a tuple so callers cannot mutate a shared result.  Errors are
    sorted by ``(path, code)`` for deterministic output.
    """

    errors: tuple[ValidationIssue, ...] = ()

    @property
    def is_valid(self) -> bool:
        return not self.errors


def load_schema(schema_path: str | Path | None = None) -> JsonObject:
    """Load and sanity-check the Workflow IR schema.

    If ``schema_path`` is omitted, the first existing candidate in
    ``_SCHEMA_CANDIDATES`` is used.
    """

    if schema_path is None:
        path = next(
            (candidate for candidate in _SCHEMA_CANDIDATES if candidate.is_file()),
            None,
        )
        if path is None:
            searched = ", ".join(str(candidate) for candidate in _SCHEMA_CANDIDATES)
            raise FileNotFoundError(f"Workflow IR schema not found; looked in: {searched}")
    else:
        path = Path(schema_path)
        if not path.is_file():
            raise FileNotFoundError(f"Workflow IR schema not found: {path}")

    resolved = path.resolve()
    stat = resolved.stat()
    return _load_schema_cached(str(resolved), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=8)
def _load_schema_cached(cache_path: str, mtime_ns: int, size: int) -> JsonObject:
    path = Path(cache_path)
    with path.open("r", encoding="utf-8") as handle:
        schema = json.load(handle)
    if not isinstance(schema, dict):
        raise ValueError(f"Workflow IR schema must be a JSON object: {path}")
    _check_supported_keywords(schema)
    return schema


def validate_workflow(
    workflow: Any,
    schema_path: str | Path | None = None,
) -> ValidationResult:
    """Validate a Workflow IR document.

    Schema errors are returned alone; semantic checks only run when the
    document has the expected shape.  Ordinary validation failures are
    returned as issues and never raised.
    """

    schema = load_schema(schema_path)
    schema_issues = _validate_json(workflow, schema, schema, "")
    if schema_issues:
        return ValidationResult(tuple(_sort_issues(schema_issues)))

    semantic_issues = _validate_semantics(workflow)
    return ValidationResult(tuple(_sort_issues(semantic_issues)))


def validate_json_document(
    document: Any,
    schema: JsonObject,
) -> list[ValidationIssue]:
    """Validate ``document`` against the supported JSON Schema subset."""

    return _sort_issues(_validate_json(document, schema, schema, ""))


# ---------------------------------------------------------------------------
# Minimal JSON Schema 2020-12 subset
# ---------------------------------------------------------------------------


def _check_supported_keywords(schema: JsonObject, path: str = "$") -> None:
    """Reject keywords this validator does not implement.

    This is intentionally strict: silently ignoring a new schema constraint
    would make the validator report a false pass.
    """

    unsupported = set(schema) - _SUPPORTED_KEYWORDS
    if unsupported:
        names = ", ".join(sorted(unsupported))
        raise ValueError(
            f"Unsupported JSON Schema keyword(s) at {path}: {names}. "
            "Extend workflow_validator.py before using them."
        )

    expected_type = schema.get("type")
    if expected_type is not None and not isinstance(expected_type, str):
        raise ValueError(f"Only a single string 'type' is supported at {path}")

    enum_values = schema.get("enum")
    if enum_values is not None and not isinstance(enum_values, list):
        raise ValueError(f"'enum' must be a list at {path}")

    minimum = schema.get("minimum")
    if minimum is not None and (
        not isinstance(minimum, (int, float)) or isinstance(minimum, bool)
    ):
        raise ValueError(f"'minimum' must be a number at {path}")

    items = schema.get("items")
    if items is not None and not isinstance(items, dict):
        raise ValueError(f"Only a single schema for 'items' is supported at {path}")

    additional = schema.get("additionalProperties")
    if additional is not None and not isinstance(additional, (bool, dict)):
        raise ValueError(
            f"'additionalProperties' must be a boolean or schema at {path}"
        )

    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, subschema in properties.items():
            _check_supported_keywords(subschema, f"{path}.properties.{name}")

    defs = schema.get("$defs")
    if isinstance(defs, dict):
        for name, subschema in defs.items():
            _check_supported_keywords(subschema, f"{path}.$defs.{name}")

    if isinstance(items, dict):
        _check_supported_keywords(items, f"{path}.items")

    if isinstance(additional, dict):
        _check_supported_keywords(additional, f"{path}.additionalProperties")


def _validate_json(
    instance: Any,
    schema: JsonObject,
    root: JsonObject,
    path: str,
) -> list[ValidationIssue]:
    """Validate ``instance`` against the supported JSON Schema subset."""

    if "$ref" in schema:
        target = _resolve_ref(root, schema["$ref"])
        issues = _validate_json(instance, target, root, path)
        # JSON Schema 2020-12 evaluates $ref siblings as well.
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        if siblings:
            issues.extend(_validate_json(instance, siblings, root, path))
        return issues

    issues: list[ValidationIssue] = []
    expected_type = schema.get("type")

    if expected_type is not None and not _matches_type(instance, expected_type):
        issues.append(
            _issue(
                "SCHEMA_TYPE",
                path or "/",
                f"expected {expected_type}, got {_type_name(instance)}",
            )
        )
        return issues

    if "enum" in schema and instance not in schema["enum"]:
        issues.append(
            _issue(
                "SCHEMA_ENUM",
                path or "/",
                f"value must be one of {schema['enum']!r}",
            )
        )

    kind = expected_type or _infer_type(instance)
    if kind == "object" and isinstance(instance, dict):
        issues.extend(_validate_object(instance, schema, root, path))
    elif kind == "array" and isinstance(instance, list):
        issues.extend(_validate_array(instance, schema, root, path))
    elif kind == "string" and isinstance(instance, str):
        issues.extend(_validate_string(instance, schema, path))
    elif (
        kind in ("integer", "number")
        and isinstance(instance, (int, float))
        and not isinstance(instance, bool)
    ):
        issues.extend(_validate_number(instance, schema, path))

    return issues


def _validate_object(
    instance: dict[str, Any],
    schema: JsonObject,
    root: JsonObject,
    path: str,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    required = schema.get("required", ())
    if isinstance(required, list):
        for key in required:
            if key not in instance:
                issues.append(
                    _issue(
                        "SCHEMA_REQUIRED",
                        _join(path, key),
                        f"required property {key!r} is missing",
                    )
                )

    properties = schema.get("properties")
    if not isinstance(properties, dict):
        properties = {}

    additional = schema.get("additionalProperties", True)
    for key, value in instance.items():
        if key in properties:
            issues.extend(_validate_json(value, properties[key], root, _join(path, key)))
        elif additional is False:
            issues.append(
                _issue(
                    "SCHEMA_ADDITIONAL_PROPERTY",
                    _join(path, key),
                    f"additional property {key!r} is not allowed",
                )
            )
        elif isinstance(additional, dict):
            issues.extend(_validate_json(value, additional, root, _join(path, key)))

    return issues


def _validate_array(
    instance: list[Any],
    schema: JsonObject,
    root: JsonObject,
    path: str,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    min_items = schema.get("minItems")
    if isinstance(min_items, int) and len(instance) < min_items:
        issues.append(
            _issue(
                "SCHEMA_MIN_ITEMS",
                path or "/",
                f"expected at least {min_items} item(s), got {len(instance)}",
            )
        )

    items = schema.get("items")
    if isinstance(items, dict):
        for index, item in enumerate(instance):
            issues.extend(_validate_json(item, items, root, _join(path, str(index))))

    return issues


def _validate_string(
    instance: str,
    schema: JsonObject,
    path: str,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    min_length = schema.get("minLength")
    if isinstance(min_length, int) and len(instance) < min_length:
        issues.append(
            _issue(
                "SCHEMA_MIN_LENGTH",
                path or "/",
                f"expected at least {min_length} character(s), got {len(instance)}",
            )
        )

    return issues


def _validate_number(
    instance: int | float,
    schema: JsonObject,
    path: str,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []

    minimum = schema.get("minimum")
    if (
        isinstance(minimum, (int, float))
        and not isinstance(minimum, bool)
        and instance < minimum
    ):
        issues.append(
            _issue(
                "SCHEMA_MINIMUM",
                path or "/",
                f"expected a value >= {minimum}, got {instance}",
            )
        )

    return issues


def _resolve_ref(root: JsonObject, ref: Any) -> JsonObject:
    """Resolve a local JSON Pointer ``$ref`` such as ``#/$defs/node``."""

    if not isinstance(ref, str) or not ref.startswith("#/"):
        raise ValueError(f"Only local JSON Pointer $ref values are supported: {ref!r}")

    current: Any = root
    for raw_token in ref[2:].split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or token not in current:
            raise ValueError(f"Unresolved $ref: {ref!r}")
        current = current[token]

    if not isinstance(current, dict):
        raise ValueError(f"$ref does not point to a schema object: {ref!r}")
    return current


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise ValueError(f"Unsupported JSON Schema type: {expected!r}")


def _infer_type(value: Any) -> str | None:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    if value is None:
        return "null"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return None


def _type_name(value: Any) -> str:
    return _infer_type(value) or type(value).__name__


# ---------------------------------------------------------------------------
# Semantic checks
# ---------------------------------------------------------------------------


def _check_duplicate_names(
    issues: list[ValidationIssue],
    definitions: list[JsonObject],
    collection: str,
    singular: str,
    code: str,
) -> None:
    seen: dict[str, int] = {}
    for index, definition in enumerate(definitions):
        name = definition["name"]
        if name in seen:
            issues.append(
                _issue(
                    code,
                    f"/{collection}/{index}/name",
                    f"duplicate {singular} name {name!r}",
                )
            )
        else:
            seen[name] = index


def _validate_semantics(workflow: JsonObject) -> list[ValidationIssue]:
    """Run checks that JSON Schema cannot express."""

    issues: list[ValidationIssue] = []

    nodes: list[JsonObject] = workflow["nodes"]
    connections: list[JsonObject] = workflow["connections"]
    input_schema: list[JsonObject] = workflow.get("input_schema", [])
    output_schema: list[JsonObject] = workflow.get("output_schema", [])

    node_index_by_id: dict[str, int] = {}
    for index, node in enumerate(nodes):
        node_id = node["id"]
        if node_id in node_index_by_id:
            issues.append(
                _issue(
                    "DUPLICATE_NODE_ID",
                    f"/nodes/{index}/id",
                    f"duplicate node id {node_id!r}",
                )
            )
            continue
        node_index_by_id[node_id] = index

    _check_duplicate_names(issues, input_schema, "input_schema", "input", "DUPLICATE_INPUT_NAME")
    _check_duplicate_names(issues, output_schema, "output_schema", "output", "DUPLICATE_OUTPUT_NAME")

    for index, node in enumerate(nodes):
        _check_duplicate_names(
            issues,
            node.get("input_schema", []),
            f"nodes/{index}/input_schema",
            "node input",
            "DUPLICATE_INPUT_NAME",
        )
        _check_duplicate_names(
            issues,
            node.get("output_schema", []),
            f"nodes/{index}/output_schema",
            "node output",
            "DUPLICATE_OUTPUT_NAME",
        )

    adjacency: list[list[int]] = [[] for _ in nodes]
    undirected: list[set[int]] = [set() for _ in nodes]

    for edge_index, connection in enumerate(connections):
        source = connection["source"]
        target = connection["target"]
        source_known = source in node_index_by_id
        target_known = target in node_index_by_id

        if not source_known:
            issues.append(
                _issue(
                    "UNKNOWN_CONNECTION_SOURCE",
                    f"/connections/{edge_index}/source",
                    f"unknown source node {source!r}",
                )
            )
        if not target_known:
            issues.append(
                _issue(
                    "UNKNOWN_CONNECTION_TARGET",
                    f"/connections/{edge_index}/target",
                    f"unknown target node {target!r}",
                )
            )

        if source == target:
            issues.append(
                _issue(
                    "SELF_LOOP",
                    f"/connections/{edge_index}",
                    f"node {source!r} cannot connect to itself",
                )
            )
            continue

        if source_known and target_known:
            source_index = node_index_by_id[source]
            target_index = node_index_by_id[target]
            adjacency[source_index].append(target_index)
            undirected[source_index].add(target_index)
            undirected[target_index].add(source_index)

    if _has_cycle(adjacency):
        issues.append(
            _issue(
                "CYCLE_DETECTED",
                "/connections",
                "workflow graph contains a cycle; the current IR has no loop construct",
            )
        )

    if len(nodes) > 1:
        reached = _reachable_from(0, undirected)
        for index in range(len(nodes)):
            if index not in reached:
                issues.append(
                    _issue(
                        "DISCONNECTED_GRAPH",
                        f"/nodes/{index}",
                        f"node at index {index} is not connected to the rest of the workflow",
                    )
                )
                break

    outgoing_by_source: dict[str, list[tuple[int, str | None]]] = {}
    for edge_index, connection in enumerate(connections):
        outgoing_by_source.setdefault(connection["source"], []).append(
            (edge_index, connection.get("label"))
        )

    processed_condition_ids: set[str] = set()
    for node in nodes:
        if node["type"] != "condition":
            continue
        node_id = node["id"]
        if node_id in processed_condition_ids:
            continue
        processed_condition_ids.add(node_id)

        outgoing = outgoing_by_source.get(node_id, [])
        seen_labels: dict[str, int] = {}
        for edge_index, label in outgoing:
            if label is None:
                issues.append(
                    _issue(
                        "MISSING_BRANCH_LABEL",
                        f"/connections/{edge_index}/label",
                        f"condition node {node_id!r} requires a non-empty label on every outgoing edge (ADR-001)",
                    )
                )
                continue
            if label in seen_labels:
                issues.append(
                    _issue(
                        "DUPLICATE_BRANCH_LABEL",
                        f"/connections/{edge_index}/label",
                        f"duplicate branch label {label!r} for condition node {node_id!r}",
                    )
                )
                continue
            seen_labels[label] = edge_index

    return issues


def _has_cycle(adjacency: list[list[int]]) -> bool:
    """Iterative DFS three-colour cycle detection."""

    state = [0] * len(adjacency)  # 0 = unvisited, 1 = visiting, 2 = done

    for start in range(len(adjacency)):
        if state[start] != 0:
            continue
        stack: list[tuple[int, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            node, next_neighbor = stack[-1]
            if next_neighbor < len(adjacency[node]):
                neighbor = adjacency[node][next_neighbor]
                stack[-1] = (node, next_neighbor + 1)
                if state[neighbor] == 1:
                    return True
                if state[neighbor] == 0:
                    state[neighbor] = 1
                    stack.append((neighbor, 0))
            else:
                state[node] = 2
                stack.pop()

    return False


def _reachable_from(start: int, undirected: list[set[int]]) -> set[int]:
    reached = {start}
    stack = [start]
    while stack:
        node = stack.pop()
        for neighbor in undirected[node]:
            if neighbor not in reached:
                reached.add(neighbor)
                stack.append(neighbor)
    return reached


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _issue(code: str, path: str, message: str) -> ValidationIssue:
    return ValidationIssue(code=code, path=path, message=message)


def _join(path: str, token: str) -> str:
    escaped = str(token).replace("~", "~0").replace("/", "~1")
    return f"{path}/{escaped}" if path else f"/{escaped}"


def _sort_issues(issues: list[ValidationIssue]) -> list[ValidationIssue]:
    return sorted(issues, key=lambda issue: (issue.path, issue.code))
