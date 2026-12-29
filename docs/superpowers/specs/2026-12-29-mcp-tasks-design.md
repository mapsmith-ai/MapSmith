# Stable MCP Tasks adapter (SEP-2663) — design

## Intent

Expose the existing durable PostgreSQL jobs through the stable `io.modelcontextprotocol/tasks`
extension on MCP protocol 2026-07-28. A capable client can submit an explicitly asynchronous
`run_operation` or `execute_plan` call, receive a durable task handle, poll it and retrieve the
ordinary tool result without keeping the execution connection open. Existing clients and the
`manage_job` contract remain supported.

This is increment C of issue #8. The autonomous mandate delegates the technical choices in this
document to the implementation session; it does not make them new product commitments by the user.

## Goals

- Advertise `io.modelcontextprotocol/tasks` only when durable mode is enabled at server startup.
- Honor the per-request `io.modelcontextprotocol/clientCapabilities` declaration; never infer
  support from a previous request or return a task to a non-declaring caller.
- Convert an accepted asynchronous `run_operation` or `execute_plan` response into the flat stable
  `CreateTaskResult` shape with `resultType: "task"`; do not reuse the removed 2025 task envelope.
- Serve `tasks/get`, `tasks/update` and `tasks/cancel` through the SDK's public extension API.
- Return the same logical `CallToolResult` that the originating tool would produce, without running
  the tool again and without exposing executable requests or private diagnostics.
- Preserve synchronous calls, legacy clients, non-task modern clients and the 31-tool surface.

## Non-goals and anti-goals

- No new queue, worker behavior, schema migration or exactly-once claim.
- No task notifications, subscriptions, `input_required` workflow, task listing or multi-tenancy.
- No support for stable Tasks on legacy protocol versions, and no reuse of the SDK's removed
  2025-11-25 `Task`/`CreateTaskResult` wire models.
- No task handle for a call that did not create or replay a durable job, including validation or
  configuration failures returned as ordinary tool errors.
- No claim that a job-level operational failure is a JSON-RPC failure. Such a task is `completed`
  with an ordinary `CallToolResult`, including `isError: true` where appropriate.

## Approaches

1. **SDK extension over the existing job service — selected.** `Extension.methods()` registers the
   three stable methods and `intercept_tool_call()` converts only eligible accepted async calls.
   This preserves the SDK boundary and reuses B's transactional persistence and recovery.
2. **A separate HTTP endpoint or hand-written dispatcher — rejected.** It would duplicate protocol
   validation, security and transport behavior and would not provide the same contract on stdio.
3. **The SDK's types-only 2025 task models — rejected.** Their nested `task`, `ttl` and notification
   names are the removed contract, not SEP-2663's flat stable shape.
4. **Store MCP wire results in the worker — rejected.** The worker owns domain results, not a client
   protocol revision. The adapter converts the stored public result at retrieval time.

## Wire contract

The extension identifier is `io.modelcontextprotocol/tasks`. Its server settings are `{}`.
Stable methods are restricted to modern protocol versions supported by the pinned SDK.

For `tools/call`, task creation occurs only when all of these hold:

- the connection uses a modern protocol version;
- the request's `_meta["io.modelcontextprotocol/clientCapabilities"].extensions` contains the
  extension identifier;
- the tool is `run_operation` or `execute_plan`;
- its arguments explicitly say `execution_mode="async"`;
- the ordinary result contains an accepted or replayed `job_id`.

The response fields are `resultType:"task"`, `taskId`, `status`, `createdAt`, `lastUpdatedAt`,
`ttlMs:null` and `pollIntervalMs:1000`. A replay of an already terminal job may return its terminal
state immediately. Durable creation has already committed before the original async result exists,
which satisfies the requirement that a returned task is immediately readable.

`tasks/get` requires the same per-request capability and returns `resultType:"complete"` with the
full current task. Unknown or malformed IDs produce JSON-RPC `-32602`. The namespace comes from the
same confined workspace used by `manage_job`; task access adds no new authorization boundary.

State mapping:

- `queued`, `running`, `retry_wait`, `cancel_requested` -> `working`;
- `succeeded` and `failed` -> `completed`, with the ordinary tool result in `result`;
- `cancelled` -> `cancelled`.

The adapter never emits `input_required`. `tasks/update` validates that the job exists, ignores
input responses as the specification permits when no request is outstanding, and acknowledges with
`resultType:"complete"`. `tasks/cancel` delegates to the existing cooperative, idempotent
cancellation and acknowledges with `resultType:"complete"`; clients may poll for the eventual state.

`lastUpdatedAt` comes from the existing `updated_at` column. Internal job views therefore expose
`operation` and `updated_at` to the adapter; the public `manage_job` shape need not change.

## Result conversion

The adapter lazily builds the SDK's public `Tool` metadata for the original `run_operation` or
`execute_plan` function and calls `FuncMetadata.convert_result` on the stored public domain result.
This uses the same output validation and content conversion as a synchronous call without invoking
the function. The result is dumped using MCP wire aliases. Protocol-era wrapping and terminal error
semantics are covered by comparisons through real clients rather than assumed from model shapes.

For a failed durable job, the result body includes the existing public result and public error, with
`isError:true`; database diagnostics and the original executable request never enter the task.
Unexpected conversion or persistence failures remain ordinary sanitized JSON-RPC internal errors.

## Implementation

- `jobs/models.py` and `jobs/store.py`: carry `operation` and `updated_at` in `JobView`.
- New `mcp_tasks.py`: stable Pydantic request/result models, capability parsing, state mapping,
  result conversion and the `Extension` implementation.
- `server.py`: register the extension only when durable mode is enabled at startup; no new MCP tool.
- README and SECURITY: document negotiation, polling, cancellation, trusted-network boundary and
  the distinction between this stable extension and the SDK's removed 2025 models.
- No new runtime dependency and no change to engine, provenance, CRS or artifact code.

## Verification

Unit tests cover every state, timestamps, flat wire names, capability absence/presence per request,
unknown IDs, ignored updates, terminal tool errors and redaction. Tests prove that the SDK's old
`CreateTaskResult` is not used.

Real MCP tests on stdio and HTTP 2026-07-28 cover:

- server discovery and per-request extension negotiation;
- accepted async operation and plan returning a task rather than a normal call result;
- polling before and after the real one-shot worker, with normal structured and text content;
- idempotent replay returning the same task ID;
- cancellation before execution and unknown-task `-32602`;
- non-declaring modern clients receiving the existing normal async result and `manage_job` flow;
- legacy clients retaining the existing contract and never receiving a stable task result;
- a second request without the capability not inheriting it from an earlier request.

Run Ruff, the durable tests with real PostgreSQL, the DB-free suite, the complete suite and the
showcase/site checks. Request independent geospatial/security and public-showcase review before
merge. Release separately only after the 0.17.0 durable-jobs release is complete.
