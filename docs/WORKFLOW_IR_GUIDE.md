# QwQ Workflow IR Guide

- **Version:** 0.2.0
- **Status:** Active contract for the current implementation
- **Schema:** `src/schemas/workflow.schema.json`
- **Validator:** `src/validators/workflow_validator.py`
- **Tests:** `tests/test_workflow_validator.py`

Changes in 0.2.0 (breaking): ADR-001 — every outgoing edge from a `condition`
node requires a non-empty `label`; ADR-002 — the interface declarations are
renamed `inputs` → `input_schema` and `outputs` → `output_schema`, and runtime
`inputs`/`outputs` now belong to the Execution Context, not the Workflow
Definition; error handling is finalized as scheme B (retry-then-fail) —
`strategy` becomes an enum and `max_retries` gains `default: 3`; additive —
nodes may declare their own `input_schema`/`output_schema` (per-node protocol)
alongside the workflow-level global protocol; nodes may also carry an optional
`comment` (a plain, non-executed UI note).

## 1. Purpose and scope

Workflow IR is the platform-independent representation of a QwQ workflow. It is
the data contract between workflow generation, validation, and future execution
backends.

This guide describes the complete contract for the current implementation. The
JSON Schema defines structural constraints; the Python validator adds semantic
constraints that JSON Schema cannot express. If this guide, the Schema, the
validator, and the tests disagree, that is a bug to be fixed together.

This is the second stabilized contract (0.2.0). It incorporates ADR-001
(condition branch labels) and ADR-002 (interface schema vs. runtime data).


## 2. Contract layers

| Layer | Responsibility |
|---|---|
| JSON Schema | Required fields, types, enums, `minLength`, `minItems`, `minimum`, `additionalProperties`; `input_schema`/`output_schema` shape |
| Python validator | Node ID uniqueness, `input_schema`/`output_schema` name uniqueness (workflow-level and per-node), connection reference integrity, graph rules, condition branch labels |
| This guide | Complete contract, semantic rules, error codes, assumptions, known limitations |

Schema errors are reported first and short-circuit semantic checks. A document
with both structural and semantic errors therefore reports only the structural
errors in one validation call.

## 3. Top-level fields

| Field | Type | Required | Rules |
|---|---|---|---|
| `id` | string | yes | Non-empty |
| `name` | string | yes | Non-empty |
| `version` | string | yes | Non-empty; `default: "0.2.0"` is an annotation only and does **not** fill a missing value |
| `description` | string | no | Any string |
| `input_schema` | array of `input` | no | Workflow-level interface declarations (global protocol); empty array allowed; see §5 |
| `output_schema` | array of `output` | no | Workflow-level interface declarations (global protocol); empty array allowed; see §5 |
| `nodes` | array of `node` | yes | At least one item |
| `connections` | array of `connection` | yes | Empty array allowed only when the graph rules permit it; see §6 |
| `error_handling` | object | no | Workflow-level error policy; see §8 |

Additional top-level fields are rejected. The workflow is invalid if any
required field is missing or has the wrong type.

Runtime fields `inputs` and `outputs` are **not** part of the Workflow
Definition. They belong to the Execution Context (§5.4) and are rejected here
with `SCHEMA_ADDITIONAL_PROPERTY`, which enforces the ADR-002 separation between
"how a workflow should run" and "how one run actually ran".

## 4. Nodes

| Field | Type | Required | Rules |
|---|---|---|---|
| `id` | string | yes | Non-empty; must be unique within the workflow |
| `type` | string | yes | One of `llm`, `tool`, `condition`, `transform`, `validation` |
| `name` | string | yes | Non-empty |
| `comment` | string | no | Optional code-comment-style note shown in the preview page; ignored at runtime |
| `config` | object | no | Free-form object; per-type config rules are not implemented in v0.2 |
| `input_schema` | array of `input` | no | Per-node input protocol declarations; see §5.3 |
| `output_schema` | array of `output` | no | Per-node output protocol declarations; see §5.3 |

Additional node fields are rejected.

Notes:

- Node IDs are exact, case-sensitive strings. There is no normalization.
- `validation` is currently only a node type label. Its runtime semantics are
  not defined by this contract.
- There are no `input`, `output`, `start`, or `end` node types in v0.2.
- Node-level `input_schema`/`output_schema` are interface declarations, part of
  the contract since 0.2.0. Node-level runtime data (`inputs`/`outputs`),
  `error_handling`, `retry`, or similar fields are not part of the contract.

## 5. Input and output schemas (interface contract)

ADR-002 (scheme C) separates the **interface contract** from **runtime data**.
The interface contract exists at **two levels**:

- **Workflow level** — top-level `input_schema` / `output_schema`: the *global
  protocol* of the whole workflow (what the workflow accepts from the caller
  and what it produces).
- **Node level** — per-node `input_schema` / `output_schema`: each node's own
  protocol (what that node consumes and produces).
- **Runtime** — `inputs` / `outputs` live in the **Execution Context**: the
  actual data of one concrete run. Not part of the Workflow Definition (§5.4).

Only the interface contract (both levels) is part of this document. The
Execution Context is described in §5.4 but is not yet modeled or validated by
this contract.

### 5.1 Declaration item shape (shared by both levels)

Input item (`input`):

| Field | Type | Required | Rules |
|---|---|---|---|
| `name` | string | yes | Non-empty; must be unique within its containing array |
| `type` | string | no | Non-empty; no type enum is defined in v0.2 |
| `required` | boolean | no | Metadata only in v0.2; the schema annotates `default: false`, but the validator does not perform runtime missing-input checks |
| `description` | string | no | Any string |

Output item (`output`):

| Field | Type | Required | Rules |
|---|---|---|---|
| `name` | string | yes | Non-empty; must be unique within its containing array |
| `type` | string | no | Non-empty; no type enum is defined in v0.2 |
| `description` | string | no | Any string |

Additional item fields are rejected at both levels.

### 5.2 Workflow-level declarations (global protocol)

Top-level `input_schema` / `output_schema` declare the interface of the whole
workflow: the contract between the workflow and its caller.

### 5.3 Node-level declarations (per-node protocol)

Each node may declare its own `input_schema` / `output_schema`: the contract
between that node and the rest of the graph.

Notes (both levels):

- Uniqueness is scoped **per array**: duplicate names within one array are
  rejected (`DUPLICATE_INPUT_NAME` / `DUPLICATE_OUTPUT_NAME`). The workflow
  level and each node level are independent namespaces — a workflow input and a
  node input may share a name, and two different nodes may declare the same
  port name.
- An input declaration and an output declaration may share the same name, at
  either level.
- Both levels are optional. A workflow or node with neither is valid.
- **No cross-level mapping is validated in v0.2**: the contract does not check
  that a workflow input is consumed by some node, nor that a node input is fed
  by an upstream node or a workflow input. Such binding checks require an
  execution/data-flow model and are future work (see §11).
- "Missing required inputs" is a runtime concern that requires concrete input
  values or node bindings. The current IR has neither, so this check is **not**
  implemented. `required: true` is currently declaration metadata only.
- Outputs are declarations; the validator does not verify that they are
  produced.

### 5.4 Execution Context (runtime data, not in this document)

The Execution Context records **one concrete run**. A proposed runtime
contract is defined in `docs/EXECUTION_CONTEXT_DESIGN.md`, with Schemas under
`src/schemas/` and a separate validator. That proposal is **not** part of the
Workflow Definition contract; the following remains a minimal reference sketch:

```json
{
  "workflow_id": "wf_content",
  "workflow_version": "0.2.0",
  "inputs": {"topic": "workflow IR"},
  "outputs": {"article": "..."},
  "status": "succeeded",
  "node_results": {}
}
```

Because the Workflow Definition rejects additional properties at every level, a
document that mixes `inputs`/`outputs` (runtime) into the definition — either
top-level or inside a node — fails validation with
`SCHEMA_ADDITIONAL_PROPERTY`. That is intentional: it enforces the ADR-002
separation at the contract boundary.

## 6. Connections

| Field | Type | Required | Rules |
|---|---|---|---|
| `source` | string | yes | Non-empty; must match an existing node `id` |
| `target` | string | yes | Non-empty; must match an existing node `id` |
| `label` | string | no | Non-empty; branch label for `condition` sources; ignored for other node types |

Additional connection fields are rejected.

Semantic rules:

1. `source` and `target` must reference existing node IDs.
2. A node cannot connect to itself (`SELF_LOOP`).
3. Cycles are rejected (`CYCLE_DETECTED`); the current IR is a DAG.
4. A workflow with more than one node must be weakly connected
   (`DISCONNECTED_GRAPH`).
5. Duplicate connections are currently allowed.
6. Multiple entry nodes are allowed as long as the graph is weakly connected.
7. A single-node workflow with an empty `connections` array is valid.
8. Connection direction is always `source` → `target`.

## 7. Condition branches (ADR-001)

ADR-001 (scheme A) governs branch labels:

1. Every outgoing edge from a `condition` node must carry a non-empty `label`.
2. Within a single `condition` node, labels must be unique.
3. Different `condition` nodes may reuse the same label.
4. A `label` only identifies a branch; it is not a condition expression.
5. Connections from non-condition nodes are not required to have a `label`.

Validator consequences:

- a missing `label` on any condition outgoing edge → `MISSING_BRANCH_LABEL`;
- a duplicate `label` within one condition node → `DUPLICATE_BRANCH_LABEL`;
- an empty `label` is a Schema error (`SCHEMA_MIN_LENGTH`), not a semantic code.

Labels are arbitrary non-empty strings; the contract does not require
`true`/`false` or any other vocabulary. Label comparison is case-sensitive.

A condition node with no outgoing edges has no labels to require and is valid.
A condition node with a single outgoing edge still needs a label.

Branch exhaustiveness, default/else branches, and branch ordering are not
defined.

The condition expression itself is not defined by the IR. It may live in the
node's free-form `config`, but v0.2 does not validate or standardize its
format.

Labels on non-condition sources are allowed by the Schema but have no meaning in
this contract.

## 8. Error handling (decided: scheme B — retry-then-fail)

The error-handling strategy is decided: **scheme B (retry-then-fail)**, with
fail-fast available as an explicit choice. Configurable fallback/continue
policies (scheme C) are future work and are not part of this contract.

`error_handling` is an optional workflow-level object. When present, `strategy`
is required.

| Field | Type | Required | Rules |
|---|---|---|---|
| `strategy` | string | yes (when `error_handling` is present) | One of `fail_fast`, `retry_then_fail` |
| `max_retries` | integer | no | Must be `>= 0`; `default: 3` is an annotation only — validation does not inject it; the execution layer applies the default when the field is omitted |

Additional error-handling fields are rejected.

Semantics:

- `fail_fast`: the first error stops the workflow immediately. `max_retries`
  is accepted but ignored.
- `retry_then_fail`: a failed step is retried up to `max_retries` times
  (default 3); if it still fails, the workflow stops. `max_retries: 0` means
  no retries (equivalent to fail-fast for that workflow).
- Which errors are retryable is a Core Orchestrator / execution-backend
  concern and is intentionally not part of this contract. v0.2 declares only
  the policy and the retry budget.
- Error handling is workflow-level only in v0.2. There is no node-level or
  connection-level error policy.
- If `error_handling` is omitted, the execution backend's default behavior
  applies; the IR does not define that default.
- Fields for fallback, backoff, timeout, or error-type filters are not part of
  the v0.2 contract (scheme C territory).

## 9. Semantic rules and error codes

### 9.1 Schema error codes

| Code | Meaning |
|---|---|
| `SCHEMA_TYPE` | Wrong JSON type |
| `SCHEMA_REQUIRED` | Required property missing |
| `SCHEMA_ENUM` | Value not in the allowed enum |
| `SCHEMA_MIN_ITEMS` | Array has fewer than `minItems` items |
| `SCHEMA_MIN_LENGTH` | String is shorter than `minLength` (including empty strings) |
| `SCHEMA_MINIMUM` | Number is below `minimum` |
| `SCHEMA_ADDITIONAL_PROPERTY` | Property not allowed by `additionalProperties: false` |

### 9.2 Semantic error codes

| Code | Meaning |
|---|---|
| `DUPLICATE_NODE_ID` | Two nodes use the same `id` |
| `UNKNOWN_CONNECTION_SOURCE` | `source` does not match any node `id` |
| `UNKNOWN_CONNECTION_TARGET` | `target` does not match any node `id` |
| `SELF_LOOP` | A connection's `source` and `target` are the same node |
| `CYCLE_DETECTED` | The directed graph contains a cycle |
| `DISCONNECTED_GRAPH` | A multi-node workflow is not weakly connected |
| `DUPLICATE_INPUT_NAME` | Two input declarations in the same `input_schema` array (workflow-level or within one node) use the same `name` |
| `DUPLICATE_OUTPUT_NAME` | Two output declarations in the same `output_schema` array (workflow-level or within one node) use the same `name` |
| `MISSING_BRANCH_LABEL` | A condition has an outgoing edge without a non-empty `label` (ADR-001) |
| `DUPLICATE_BRANCH_LABEL` | A condition has two outgoing edges with the same `label` |

Empty node IDs and empty connection endpoints are reported as
`SCHEMA_MIN_LENGTH`, not as separate semantic codes. The earlier
`EMPTY_NODE_ID` and `EMPTY_CONNECTION_ENDPOINT` codes were removed during the
0.1.0 contract stabilization so that the Schema and validator agree.

Each issue contains a stable `code`, a JSON Pointer `path` (for example
`/nodes/1/id`), and a human-readable `message`. Errors are sorted by
`(path, code)` for deterministic output.

## 10. Graph assumptions

The current contract makes these assumptions. They are implementation
decisions, not claims that the original architecture document specified them:

- the workflow graph must be a DAG;
- self-loops are invalid;
- a workflow with more than one node must be weakly connected;
- multiple entry nodes are allowed;
- a single-node workflow with no connections is valid;
- duplicate connections are allowed.

If the product direction changes any of these assumptions, update the Schema
(where expressible), validator, this guide, and tests together.

## 11. Known limitations

The following are intentionally not implemented in v0.2:

- an Execution Context schema; runtime `inputs`/`outputs`, run status, and
  per-node results are out of scope (see §5.4);
- runtime "missing required input" validation, because the Workflow Definition
  carries no concrete input values (runtime data lives in the Execution Context);
- per-node-type `config` schemas; `config` is only checked to be an object;
- the runtime semantics of the `validation` node type;
- a standardized condition-expression format;
- branch exhaustiveness, default/else branches, or branch ordering;
- semantic version validation; `version` is any non-empty string;
- duplicate-connection detection;
- a JSON Schema `$id` or separate schema-version field;
- node-level or connection-level error handling;
- retryable-error classification; it belongs to the Core Orchestrator /
  execution backend (§8);
- input/output type enums for `input_schema`/`output_schema`;
- workflow↔node protocol mapping validation (e.g., whether a node input is fed
  by a workflow input or an upstream node); see §5;
- output-production validation;
- secret handling inside `config`;
- `additionalProperties: true` extension objects. Unknown fields are rejected at
  every defined level.

## 12. Examples

### 12.1 Minimal valid workflow

```json
{
  "id": "wf_min",
  "name": "minimal",
  "version": "0.2.0",
  "nodes": [
    {"id": "n1", "type": "llm", "name": "Only node"}
  ],
  "connections": []
}
```

### 12.2 Workflow with schemas, conditions, and error handling

```json
{
  "id": "wf_content",
  "name": "content_pipeline",
  "version": "0.2.0",
  "description": "Draft, check, revise, and publish content.",
  "input_schema": [
    {"name": "topic", "type": "string", "required": true}
  ],
  "output_schema": [
    {"name": "article", "type": "string"}
  ],
  "error_handling": {
    "strategy": "retry_then_fail",
    "max_retries": 2
  },
  "nodes": [
    {"id": "draft", "type": "llm", "name": "Draft",
     "input_schema": [{"name": "topic", "type": "string", "required": true}],
     "output_schema": [{"name": "draft_text", "type": "string"}]},
    {"id": "check", "type": "condition", "name": "Quality check"},
    {"id": "publish", "type": "tool", "name": "Publish"},
    {"id": "revise", "type": "llm", "name": "Revise"}
  ],
  "connections": [
    {"source": "draft", "target": "check"},
    {"source": "check", "target": "publish", "label": "pass"},
    {"source": "check", "target": "revise", "label": "fail"},
    {"source": "revise", "target": "publish"}
  ]
}
```

### 12.3 Invalid: runtime data mixed into the definition

This is rejected with `SCHEMA_ADDITIONAL_PROPERTY` because `inputs` belongs to
the Execution Context, not the Workflow Definition:

```json
{
  "id": "wf_bad",
  "name": "bad",
  "version": "0.2.0",
  "input_schema": [{"name": "topic", "type": "string"}],
  "inputs": {"topic": "workflow IR"},
  "nodes": [{"id": "n1", "type": "llm", "name": "Only"}],
  "connections": []
}
```

### 12.4 Invalid: unlabeled condition branch

With ADR-001, a `condition` node with two outgoing edges must label both:

```json
{
  "id": "wf_bad_label",
  "name": "bad_label",
  "version": "0.2.0",
  "nodes": [
    {"id": "n1", "type": "llm", "name": "Start"},
    {"id": "c", "type": "condition", "name": "Check"},
    {"id": "a", "type": "tool", "name": "A"},
    {"id": "b", "type": "tool", "name": "B"}
  ],
  "connections": [
    {"source": "n1", "target": "c"},
    {"source": "c", "target": "a", "label": "pass"},
    {"source": "c", "target": "b"}
  ]
}
```

The edge `c -> b` has no label, so validation reports `MISSING_BRANCH_LABEL`.

## 13. Change policy

- Schema, validator, this guide, and tests must change together.
- Additive optional fields are backward-compatible only after the Schema and
  this guide are updated.
- Removing or renaming fields, changing types, or tightening constraints is a
  breaking change and requires a version bump.
- Semantic rules that JSON Schema cannot express belong in the validator and
  must be documented in §9 and §10.
