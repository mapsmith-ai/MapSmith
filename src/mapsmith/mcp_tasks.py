"""Stable MCP Tasks extension (SEP-2663) over durable MapSmith jobs."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from mcp import Method
from mcp.types import (
    CLIENT_CAPABILITIES_META_KEY,
    CallToolResult,
    RequestParams,
    Result,
    TextContent,
)
from pydantic import BaseModel, Field, model_validator

from .jobs.models import JobState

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
            raise ValueError("a completed task requires its ordinary result")
        if self.status == "failed" and self.error is None:
            raise ValueError("a failed task requires its JSON-RPC error")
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
