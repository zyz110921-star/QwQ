# QwQ Execution Context Design

- **Version:** 0.1.0
- **Status:** Proposed runtime contract
- **Workflow contract:** `docs/WORKFLOW_IR_GUIDE.md` v0.2.0
- **Context Schema:** `src/schemas/execution_context.schema.json`
- **Event Log Schema:** `src/schemas/execution_events.schema.json`
- **Validator:** `src/validators/execution_context_validator.py`
- **Tests:** `tests/test_execution_context_validator.py`

## 1. Purpose and scope

The Execution Context records **one concrete run** of a Workflow Definition.
The Workflow Definition describes how a workflow should run; the Execution
Context records how one run actually ran.

This document defines the proposed runtime record for:

- workflow-level status, inputs, outputs, and terminal error;
- per-node status, inputs, outputs, attempts, branch selection, and skip reason;
- the order in which logical node executions started;
- an append-only event log that can be stored independently of the context
  snapshot.

This contract does not define:

- scheduling or fan-in semantics;
- condition-expression syntax;
- retryable-error classification;
- secret redaction or external payload references;
- loop execution or repeated activation of the same node.

Those concerns belong to the Core Orchestrator, execution backend, or a later
contract version.

## 2. Contract layers

| Layer | Responsibility |
|---|---|
| Context Schema | Required fields, scalar types, status enums, closed object boundaries |
| Event Log Schema | Event shape, event type enum, sequence bounds, closed object boundaries |
| Semantic validator | Node-ID coverage, one logical execution per node, status/attempt consistency, timestamps, condition branches, execution-order reconciliation |
| This document | Runtime model, invariants, examples, storage guidance, and test contract |

Schema errors are returned before semantic errors. A document that fails the
Schema does not receive semantic cross-validation in the same call.

## 3. Core decisions

### D1 — Runtime data is separate from the Workflow Definition

Runtime `inputs`, `outputs`, statuses, attempts, and results belong to the
Execution Context. They must not be added to the Workflow Definition or its
nodes. The Workflow IR Schema already rejects those fields with
`SCHEMA_ADDITIONAL_PROPERTY`.

### D2 — `node_results` is an object indexed by node ID

`node_results` is a JSON object whose keys are Workflow Definition node IDs:

```json
{
  "node_results": {
    "extract": {"status": "succeeded", "attempts": []},
    "summarize": {"status": "running", "attempts": []}
  }
}
```

This representation is possible because Workflow IR v0.2 enforces unique node
IDs. When a context is validated against a workflow, `node_results` must cover
exactly the same node-ID set:

- a missing node produces `MISSING_NODE_RESULT`;
- an unknown node produces `UNKNOWN_NODE_RESULT`.

Pending and skipped nodes must also have entries so a context snapshot is
complete at every point in the run.

### D3 — One logical execution per node per run

For Execution Context v0.1.0, a workflow node executes **at most once** per
run. A retry does not create a second logical execution; it creates another
attempt under the same node result.

This follows from current Workflow IR constraints:

- node IDs are unique;
- the graph is a DAG;
- self-loops and cycles are invalid;
- the current IR has no loop construct;
- duplicate connections are allowed but do not imply duplicate execution.

The validator enforces this rule in two places:

1. `execution_order` may contain each node ID at most once;
2. an event log may contain at most one `node_started` event per node ID.

Repeated attempts are valid only as entries in `node_results.<node_id>.attempts`.

### D4 — Attempts are ordered and numbered explicitly

Each node result owns an `attempts` array. Attempt numbers must be consecutive
and start at 1:

```json
"attempts": [
  {
    "attempt": 1,
    "status": "failed",
    "started_at": "2026-01-01T10:00:03+08:00",
    "ended_at": "2026-01-01T10:00:05+08:00",
    "error": {"code": "TIMEOUT", "message": "model request timed out"}
  },
  {
    "attempt": 2,
    "status": "succeeded",
    "started_at": "2026-01-01T10:00:05+08:00",
    "ended_at": "2026-01-01T10:00:08+08:00"
  }
]
```

Rules:

- only the latest attempt may have status `running`;
- only a failed attempt may be followed by another attempt;
- a failed attempt requires an `error` object;
- a running or succeeded attempt must not have an `error` object;
- the node's final status must match the final attempt status.

### D5 — Node status is explicit and enumerable

Node status is one of:

```text
pending | running | succeeded | failed | skipped | cancelled
```

Workflow status is one of:

```text
pending | running | succeeded | failed | cancelled
```

Attempt status is one of:

```text
running | succeeded | failed | cancelled
```

Status-specific invariants:

| Status | Required fields | Forbidden fields |
|---|---|---|
| `pending` | `status`, `attempts: []` | timestamps, `error`, `branch_taken`, `skip_reason` |
| `running` | `started_at`, at least one attempt | `ended_at` |
| `succeeded` | `started_at`, `ended_at`, final succeeded attempt | `error`, `skip_reason` |
| `failed` | `started_at`, `ended_at`, final failed attempt, `error` | `skip_reason` |
| `skipped` | `skip_reason`, `attempts: []` | `started_at`, attempts, `error` |
| `cancelled` | `started_at` and `ended_at` when it started | `skip_reason` |

A skipped node has zero attempts and does not appear in `execution_order`.

### D6 — `execution_order` is a compact execution projection

`execution_order` is an array of node IDs ordered by when each logical node
execution started:

```json
"execution_order": ["extract", "classify", "summarize"]
```

Rules:

- each entry must identify a node in `node_results`;
- each node ID may appear at most once;
- every node with at least one attempt must appear exactly once;
- pending and skipped nodes do not appear;
- array order is the semantic order.

The field is intentionally compact. It is sufficient for reconstructing the
node-start order without storing the full audit log.

### D7 — Event records are independent, append-only storage

The Execution Context is a mutable snapshot of the latest known state. The
Execution Event Log is an independently stored append-only audit trail.

The event log has its own document and Schema:

```json
{
  "run_id": "run_001",
  "events": [
    {
      "sequence": 1,
      "timestamp": "2026-01-01T10:00:00+08:00",
      "type": "node_started",
      "node_id": "extract"
    }
  ]
}
```

Rules:

- every event has an explicit integer `sequence`;
- sequence values must be consecutive and start at 1;
- timestamps must be non-decreasing in sequence order;
- events are immutable after being appended;
- `run_id` connects an independently stored log to its context;
- the ordered `node_started` events must reproduce the context's
  `execution_order` when the two records are cross-validated;
- attempt events are identified by `(node_id, attempt)`;
- an `attempt_finished` event requires a preceding `attempt_started` event.

Event types are:

```text
workflow_started | workflow_finished |
node_started | node_finished | node_skipped |
attempt_started | attempt_finished
```

The compact `execution_order` remains in the context so consumers that only
need ordering do not have to replay the complete event log.

### D8 — Condition results record the selected branch label

A succeeded `condition` node with outgoing branches must record
`branch_taken`. The value must equal one of that condition node's outgoing
connection labels from the Workflow Definition.

Nodes on unselected branches are normally recorded as `skipped` with a
`skip_reason`. A non-condition node must not record `branch_taken`.

The runtime expression used to choose the branch remains outside this
contract, as it is outside Workflow IR v0.2.

### D9 — Timestamps are ISO 8601 datetimes with timezones

All timestamps must be ISO 8601 datetimes with an explicit timezone, such as:

```text
2026-01-01T10:00:00+08:00
2026-01-01T02:00:00Z
```

Naive datetimes are invalid. `ended_at` must be greater than or equal to the
corresponding `started_at`.

## 4. Execution Context structure

| Field | Required | Meaning |
|---|---|---|
| `run_id` | yes | Unique identifier for this run |
| `workflow_id` | yes | ID of the Workflow Definition being executed |
| `workflow_version` | yes | Version of that definition |
| `status` | yes | Overall workflow status |
| `inputs` | yes | Concrete workflow input values |
| `outputs` | yes | Final workflow output values; empty until produced |
| `started_at` | yes | Workflow start timestamp |
| `ended_at` | terminal statuses only | Workflow finish timestamp |
| `execution_order` | yes | Node IDs in logical start order |
| `node_results` | yes | Per-node result map indexed by node ID |
| `error` | failed workflow only | Terminal workflow error |

`node_results.<node_id>` contains:

| Field | Required | Meaning |
|---|---|---|
| `status` | yes | Node status |
| `attempts` | yes | Ordered retry attempts |
| `inputs` | when available | Concrete values consumed by the node |
| `outputs` | when produced | Concrete values produced by the node |
| `started_at` | started nodes | Node start timestamp |
| `ended_at` | terminal started nodes | Node finish timestamp |
| `branch_taken` | succeeded condition with branches | Selected branch label |
| `skip_reason` | skipped nodes | Why the node did not run |
| `error` | failed nodes | Final node error |

## 5. Event Log structure

| Field | Required | Meaning |
|---|---|---|
| `run_id` | yes | Run this event log belongs to |
| `events` | yes | Append-only event array |

Each event contains:

| Field | Required | Meaning |
|---|---|---|
| `sequence` | yes | Explicit order, starting at 1 |
| `timestamp` | yes | Event timestamp |
| `type` | yes | Event type enum |
| `node_id` | node/attempt events | Workflow node ID |
| `attempt` | attempt events | Attempt number |
| `status` | finish events | Terminal or running status |
| `error` | failed events | Structured error |
| `details` | no | Backend-specific extension object |

## 6. End-to-end example

A condition selects `summary`, so `escalate` is skipped. `summarize` fails
once, retries, and succeeds without receiving a second logical execution.

```json
{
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
      "outputs": {"extracted_text": "extracted content"},
      "started_at": "2026-01-01T10:00:00+08:00",
      "ended_at": "2026-01-01T10:00:02+08:00",
      "attempts": [
        {
          "attempt": 1,
          "status": "succeeded",
          "started_at": "2026-01-01T10:00:00+08:00",
          "ended_at": "2026-01-01T10:00:02+08:00"
        }
      ]
    },
    "classify": {
      "status": "succeeded",
      "branch_taken": "summary",
      "started_at": "2026-01-01T10:00:02+08:00",
      "ended_at": "2026-01-01T10:00:03+08:00",
      "attempts": [
        {
          "attempt": 1,
          "status": "succeeded",
          "started_at": "2026-01-01T10:00:02+08:00",
          "ended_at": "2026-01-01T10:00:03+08:00"
        }
      ]
    },
    "summarize": {
      "status": "succeeded",
      "outputs": {"summary": "final summary"},
      "started_at": "2026-01-01T10:00:03+08:00",
      "ended_at": "2026-01-01T10:00:08+08:00",
      "attempts": [
        {
          "attempt": 1,
          "status": "failed",
          "started_at": "2026-01-01T10:00:03+08:00",
          "ended_at": "2026-01-01T10:00:05+08:00",
          "error": {"code": "TIMEOUT", "message": "model request timed out"}
        },
        {
          "attempt": 2,
          "status": "succeeded",
          "started_at": "2026-01-01T10:00:05+08:00",
          "ended_at": "2026-01-01T10:00:08+08:00"
        }
      ]
    },
    "escalate": {
      "status": "skipped",
      "skip_reason": "condition branch was not selected",
      "attempts": []
    }
  }
}
```

## 7. Validation error codes

The semantic validator currently defines these contract-specific codes:

| Area | Codes |
|---|---|
| Node coverage | `MISSING_NODE_RESULT`, `UNKNOWN_NODE_RESULT`, `INVALID_WORKFLOW_REFERENCE` |
| Logical execution | `DUPLICATE_LOGICAL_EXECUTION`, `EXECUTION_ORDER_WITHOUT_ATTEMPT`, `MISSING_EXECUTION_ORDER` |
| Attempts | `MISSING_ATTEMPT`, `UNEXPECTED_ATTEMPT`, `INVALID_ATTEMPT_SEQUENCE`, `NON_FINAL_RUNNING_ATTEMPT`, `INVALID_RETRY_ATTEMPT_STATUS`, `NODE_STATUS_ATTEMPT_MISMATCH`, `MISSING_ATTEMPT_ERROR`, `UNEXPECTED_ATTEMPT_ERROR` |
| Node fields | `UNEXPECTED_NODE_FIELD`, `MISSING_NODE_STARTED_AT`, `UNEXPECTED_NODE_STARTED_AT`, `UNEXPECTED_NODE_ENDED_AT`, `MISSING_NODE_ENDED_AT`, `MISSING_NODE_ERROR`, `UNEXPECTED_NODE_ERROR` |
| Branches and skips | `MISSING_SKIP_REASON`, `UNEXPECTED_SKIP_REASON`, `MISSING_BRANCH_TAKEN`, `UNKNOWN_BRANCH_TAKEN`, `UNEXPECTED_BRANCH_TAKEN` |
| Workflow status | `UNEXPECTED_EXECUTION_ORDER`, `MISSING_WORKFLOW_ERROR`, `UNEXPECTED_WORKFLOW_ERROR`, `INVALID_SUCCESS_NODE_STATUS`, `MISSING_FAILED_NODE`, `RUNNING_NODE_IN_FAILED_WORKFLOW` |
| Timestamps | `INVALID_TIMESTAMP`, `MISSING_ENDED_AT`, `UNEXPECTED_ENDED_AT`, `TIMESTAMP_ORDER` |
| Event log | `INVALID_EVENT_SEQUENCE`, `EVENT_TIMESTAMP_REGRESSION`, `RUN_ID_MISMATCH`, `UNKNOWN_EVENT_NODE`, `EXECUTION_ORDER_MISMATCH`, `MISSING_EVENT_NODE_ID`, `UNEXPECTED_EVENT_FIELD`, `MISSING_EVENT_ATTEMPT`, `UNEXPECTED_EVENT_ATTEMPT`, `MISSING_EVENT_STATUS`, `INVALID_EVENT_STATUS`, `UNEXPECTED_EVENT_STATUS`, `MISSING_EVENT_ERROR`, `UNEXPECTED_EVENT_ERROR`, `DUPLICATE_ATTEMPT_STARTED`, `ATTEMPT_FINISH_WITHOUT_START`, `DUPLICATE_ATTEMPT_FINISHED` |

Structural failures use the shared `SCHEMA_*` error codes from the Workflow IR
validator's JSON Schema subset.

## 8. Test contract

`tests/test_execution_context_validator.py` is the executable proof for this
design. Every future change to the Schemas, validator, or this document must
preserve or intentionally update these tests.

| Decision | Test coverage |
|---|---|
| Valid complete context and independent event log | `test_valid_context_and_independent_event_log` |
| `node_results` uses exact workflow node IDs | `test_node_results_are_indexed_by_workflow_node_id` |
| Node status is enumerable | `test_every_node_status_is_enumerated` |
| One logical execution per node; retries stay in `attempts` | `test_one_logical_execution_per_node_but_multiple_retry_attempts` |
| Attempt numbering | `test_attempt_numbers_must_be_consecutive` |
| Final attempt determines node status | `test_node_status_must_match_final_attempt` |
| Skipped nodes | `test_skipped_node_requires_reason_and_no_attempts` |
| Condition branch labels | `test_condition_branch_must_match_workflow_label`, `test_non_condition_node_cannot_record_branch` |
| Execution order coverage | `test_execution_order_must_cover_started_nodes_once` |
| Failed workflow consistency | `test_failed_workflow_requires_failed_node_and_error` |
| Independent event-log identity | `test_event_log_is_independent_but_reconciled_by_run_id` |
| Explicit event ordering | `test_event_log_sequence_is_explicit_and_consecutive` |
| Event/context order reconciliation | `test_event_log_reproduces_execution_order` |
| Event-level single logical execution | `test_event_log_rejects_second_logical_execution_for_same_node` |
| Attempt event pairing | `test_attempt_finish_requires_attempt_start` |

## 9. Known limitations

The following are intentionally not defined in v0.1.0:

- loops or repeated logical activations of one node;
- fan-in scheduling semantics when a node has multiple incoming connections;
- cancellation details before a node starts;
- partial workflow outputs on failure;
- payload size limits and external payload references;
- secret redaction;
- distributed-clock skew handling beyond monotonic sequence order;
- persistence format for a database or message queue;
- event retention and compaction policies.

If loops are introduced, `node_results` must be revised because a node ID can
no longer uniquely identify one logical execution. A future version would need
a separate `execution_id` or `activation_id` per activation.

## 10. Change policy

- Context Schema, Event Log Schema, validator, this document, and tests must
  change together.
- Adding optional fields is additive only after the relevant Schema and this
  document are updated.
- Changing a status enum, field type, execution cardinality, event ordering,
  or error-code meaning is a breaking change and requires a version bump.
- New runtime fields must not be added to the Workflow Definition as a way to
  bypass the Execution Context boundary.
