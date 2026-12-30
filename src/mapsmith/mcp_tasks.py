"""Stable MCP Tasks extension (SEP-2663) over durable MapSmith jobs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from mcp import Method
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CLIENT_CAPABILITIES_META_KEY,
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    CallToolResult,
    RequestParams,
    Result,
    TextContent,
)
from mcp.types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field, model_validator

from .errors import DomainValueError
from .jobs.models import JobError, JobState

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
_TASK_STATUS = Literal["working", "input_required", "completed", "cancelled", "failed"]
_STATUS = {
    JobState.QUEUED: "working",
    JobState.RUNNING: "working",
    JobState.RETRY_WAIT: "working",
    JobState.CANCEL_REQUESTED: "working",
    JobState.SUCCEEDED: "completed",
    JobState.FAILED: "completed",
    JobState.CANCELLED: "cancelled",
}


class TaskIdParams(RequestParams):
    task_id: str = Field(alias="taskId")


class UpdateTaskParams(TaskIdParams):
    input_responses: dict[str, Any] = Field(default_factory=dict, alias="inputResponses")


class StableTask(Result):
    task_id: str = Field(alias="taskId")
    status: _TASK_STATUS
    status_message: str | None = Field(default=None, alias="statusMessage")
    created_at: str = Field(alias="createdAt")
    last_updated_at: str = Field(alias="lastUpdatedAt")
    ttl_ms: int | None = Field(alias="ttlMs")
    poll_interval_ms: int | None = Field(default=1000, alias="pollIntervalMs")


class CreateStableTaskResult(StableTask):
    result_type: Literal["task"] = Field(default="task", alias="resultType")


class GetStableTaskResult(StableTask):
    result_type: Literal["complete"] = Field(default="complete", alias="resultType")
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    @model_validator(mode="after")
    def terminal_payload_is_complete(self):
        if self.status == "completed" and self.result is None:
            raise DomainValueError("a completed task requires its ordinary result")
        if self.status == "failed" and self.error is None:
            raise DomainValueError("a failed task requires its JSON-RPC error")
        return self


class CompleteResult(Result):
    result_type: Literal["complete"] = Field(default="complete", alias="resultType")


GET_TASK = Method("tasks/get", TaskIdParams, GetStableTaskResult, name_param="taskId")
UPDATE_TASK = Method("tasks/update", UpdateTaskParams, CompleteResult, name_param="taskId")
CANCEL_TASK = Method("tasks/cancel", TaskIdParams, CompleteResult, name_param="taskId")


def request_declares_tasks(ctx) -> bool:
    meta = getattr(ctx, "meta", None)
    if not isinstance(meta, Mapping):
        return False
    capabilities = meta.get(CLIENT_CAPABILITIES_META_KEY)
    if isinstance(capabilities, BaseModel):
        capabilities = capabilities.model_dump(by_alias=True, mode="json")
    if not isinstance(capabilities, Mapping):
        return False
    extensions = capabilities.get("extensions")
    return isinstance(extensions, Mapping) and TASKS_EXTENSION in extensions


def public_tool_result(view) -> dict[str, Any]:
    if view.status is JobState.FAILED:
        public = {"result": view.result, "error": view.error or "durable execution failed"}
        result = CallToolResult(
            content=[TextContent(type="text", text=json.dumps(public, ensure_ascii=False))],
            is_error=True,
        )
    else:
        from mcp.server.mcpserver.tools import Tool

        from . import server

        fn = server.execute_plan if view.operation == "execute_plan" else server.run_operation
        result = Tool.from_function(fn).fn_metadata.convert_result(view.result)
        assert isinstance(result, CallToolResult)
    return result.model_dump(by_alias=True, mode="json", exclude_none=True)


def task_wire(result: StableTask) -> dict[str, Any]:
    data = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    data["ttlMs"] = result.ttl_ms
    return data


def task_view(view, *, creating=False) -> Result:
    fields = {
        "task_id": str(view.job_id),
        "status": _STATUS[view.status],
        "created_at": view.created_at.isoformat(),
        "last_updated_at": view.updated_at.isoformat(),
        "ttl_ms": None,
        "poll_interval_ms": 1000,
    }
    if creating:
        return CreateStableTaskResult(**fields)
    result = public_tool_result(view) if view.status in {JobState.SUCCEEDED, JobState.FAILED} else None
    return GetStableTaskResult(**fields, result=result)


def _accepted_job_id(result) -> str | None:
    if isinstance(result, CallToolResult):
        if result.is_error:
            return None
        payload = result.structured_content
    elif isinstance(result, Mapping):
        if result.get("isError"):
            return None
        payload = result.get("structuredContent")
    else:
        return None
    if isinstance(payload, Mapping) and "job_id" not in payload and set(payload) == {"result"}:
        payload = payload["result"]
    if not isinstance(payload, Mapping):
        return None
    job_id = payload.get("job_id")
    return job_id if isinstance(job_id, str) and job_id else None


def _require_tasks(ctx) -> None:
    if not request_declares_tasks(ctx):
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message="Missing required client capability",
            data={"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
        )


def _job(job_id: str):
    from . import workspace
    from .jobs.service import get, require_durable_config

    try:
        return get(require_durable_config(workspace.root()), job_id)
    except JobError as exc:
        if exc.code == "JOB_NOT_FOUND":
            raise MCPError(INVALID_PARAMS, "Failed to retrieve task: Task not found") from None
        raise


async def _initialize_without_stable_tasks(ctx, call_next):
    result = await call_next(ctx)
    if ctx.method != "initialize" or not isinstance(result, dict):
        return result
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict):
        return result
    extensions = capabilities.get("extensions")
    if not isinstance(extensions, dict) or TASKS_EXTENSION not in extensions:
        return result
    remaining = {key: value for key, value in extensions.items() if key != TASKS_EXTENSION}
    filtered = dict(capabilities)
    if remaining:
        filtered["extensions"] = remaining
    else:
        filtered.pop("extensions", None)
    return {**result, "capabilities": filtered}


class MapSmithTasksExtension(Extension):
    identifier = TASKS_EXTENSION

    def settings(self) -> dict[str, Any]:
        return {}

    def methods(self) -> Sequence[MethodBinding]:
        versions = frozenset(MODERN_PROTOCOL_VERSIONS)
        return (
            GET_TASK.server_binding(self.get, protocol_versions=versions),
            UPDATE_TASK.server_binding(self.update, protocol_versions=versions),
            CANCEL_TASK.server_binding(self.cancel, protocol_versions=versions),
        )

    async def intercept_tool_call(self, params, ctx, call_next):
        eligible = (
            ctx.protocol_version in MODERN_PROTOCOL_VERSIONS
            and params.name in {"run_operation", "execute_plan"}
            and (params.arguments or {}).get("execution_mode") == "async"
            and request_declares_tasks(ctx)
        )
        result = await call_next(ctx)
        job_id = _accepted_job_id(result) if eligible else None
        if job_id is None:
            return result
        return task_wire(task_view(_job(job_id), creating=True))

    async def get(self, ctx, params: TaskIdParams) -> GetStableTaskResult:
        _require_tasks(ctx)
        return task_view(_job(params.task_id))

    async def update(self, ctx, params: UpdateTaskParams) -> CompleteResult:
        _require_tasks(ctx)
        _job(params.task_id)
        return CompleteResult()

    async def cancel(self, ctx, params: TaskIdParams) -> CompleteResult:
        from . import workspace
        from .jobs.service import request_cancel, require_durable_config

        _require_tasks(ctx)
        try:
            request_cancel(require_durable_config(workspace.root()), params.task_id)
        except JobError as exc:
            if exc.code == "JOB_NOT_FOUND":
                raise MCPError(INVALID_PARAMS, "Failed to cancel task: Task not found") from None
            raise
        return CompleteResult()
