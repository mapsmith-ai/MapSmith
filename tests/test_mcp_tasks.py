"""Stable SEP-2663 wire models and their mapping from durable jobs."""

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CLIENT_CAPABILITIES_META_KEY, CallToolRequestParams, CallToolResult
from pydantic import ValidationError

from mapsmith import mcp_tasks as tasks_module
from mapsmith.jobs.models import EnqueueRequest, JobState, JobView
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import enqueue, require_durable_config
from mapsmith.mcp_tasks import (
    TASKS_EXTENSION,
    CreateStableTaskResult,
    GetStableTaskResult,
    MapSmithTasksExtension,
    TaskIdParams,
    UpdateTaskParams,
    public_tool_result,
    request_declares_tasks,
    task_view,
)

JOB_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")
CREATED = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
UPDATED = datetime(2026, 12, 29, 10, 1, tzinfo=UTC)


def _view(status=JobState.QUEUED, *, result=None, error=None):
    return JobView(
        job_id=JOB_ID,
        operation="buffer_layer",
        status=status,
        attempt=1,
        max_attempts=3,
        result=result,
        error=error,
        created_at=CREATED,
        started_at=None,
        finished_at=None,
        updated_at=UPDATED,
    )


def _wire(result):
    return result.model_dump(by_alias=True, mode="json", exclude_none=True)


def test_creation_uses_the_flat_stable_task_shape():
    result = task_view(_view(), creating=True)

    assert isinstance(result, CreateStableTaskResult)
    assert _wire(result) | {"ttlMs": result.ttl_ms} == {
        "resultType": "task",
        "taskId": str(JOB_ID),
        "status": "working",
        "createdAt": "2026-12-29T10:00:00+00:00",
        "lastUpdatedAt": "2026-12-29T10:01:00+00:00",
        "ttlMs": None,
        "pollIntervalMs": 1000,
    }
    assert "task" not in _wire(result)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (JobState.QUEUED, "working"),
        (JobState.RUNNING, "working"),
        (JobState.RETRY_WAIT, "working"),
        (JobState.CANCEL_REQUESTED, "working"),
        (JobState.SUCCEEDED, "completed"),
        (JobState.FAILED, "completed"),
        (JobState.CANCELLED, "cancelled"),
    ],
)
def test_every_job_state_has_a_stable_task_status(state, expected):
    result = {"ran": state is JobState.SUCCEEDED} if state in {JobState.SUCCEEDED, JobState.FAILED} else None
    task = task_view(_view(state, result=result, error="known failure" if state is JobState.FAILED else None))
    assert isinstance(task, GetStableTaskResult)
    assert task.status == expected


def test_a_terminal_result_is_required_for_a_completed_task():
    with pytest.raises(ValidationError):
        GetStableTaskResult(
            taskId=str(JOB_ID),
            status="completed",
            createdAt=CREATED.isoformat(),
            lastUpdatedAt=UPDATED.isoformat(),
            ttlMs=None,
        )


def test_a_successful_job_uses_the_original_tool_result_contract():
    task = task_view(
        _view(JobState.SUCCEEDED, result={"ran": True, "operation": "buffer_layer", "output_path": "out.parquet"})
    )

    assert task.status == "completed"
    assert task.result is not None
    assert task.result["isError"] is False
    assert task.result["structuredContent"]["ran"] is True
    assert json.loads(task.result["content"][0]["text"])["output_path"] == "out.parquet"


def test_a_failed_job_is_a_completed_task_with_a_public_tool_error():
    task = task_view(
        _view(JobState.FAILED, result={"ran": False, "operation": "buffer_layer"}, error="known failure")
    )

    assert task.status == "completed"
    assert task.result["isError"] is True
    assert "known failure" in json.dumps(task.result)
    assert "request" not in task.result


def test_capability_is_read_only_from_the_current_request():
    capable = SimpleNamespace(
        meta={CLIENT_CAPABILITIES_META_KEY: {"extensions": {TASKS_EXTENSION: {}}}}
    )
    absent = SimpleNamespace(meta={CLIENT_CAPABILITIES_META_KEY: {"extensions": {}}})
    malformed = SimpleNamespace(meta={CLIENT_CAPABILITIES_META_KEY: {"extensions": TASKS_EXTENSION}})
    no_meta = SimpleNamespace(meta=None)

    assert request_declares_tasks(capable)
    assert not request_declares_tasks(absent)
    assert not request_declares_tasks(malformed)
    assert not request_declares_tasks(no_meta)
    assert not request_declares_tasks(SimpleNamespace(meta={CLIENT_CAPABILITIES_META_KEY: None}))


def test_public_tool_result_does_not_execute_the_original_tool():
    view = _view(JobState.SUCCEEDED, result={"ran": True, "operation": "buffer_layer"})

    first = public_tool_result(view)
    second = public_tool_result(view)

    assert first == second
    assert first["isError"] is False


def _capable():
    return SimpleNamespace(
        meta={CLIENT_CAPABILITIES_META_KEY: {"extensions": {TASKS_EXTENSION: {}}}},
        protocol_version="2026-07-28",
    )


def _accepted_job(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.setenv("MAPSMITH_DURABLE_JOBS", "1")
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    migrate(postgres_url)
    output = tmp_path / "out.parquet"
    request = EnqueueRequest(
        namespace=require_durable_config(tmp_path),
        operation="buffer_layer",
        request={"input_path": "input.parquet", "output_path": str(output)},
        idempotency_key="task-methods",
        workspace=str(tmp_path),
        output_paths=[str(output)],
        created_with_version="0.17.0",
    )
    return enqueue(request)


def _params(method, job_id):
    if method == "update":
        return UpdateTaskParams(taskId=job_id, inputResponses={"unused": {"action": "accept"}})
    return TaskIdParams(taskId=job_id)


@pytest.mark.parametrize("method", ["get", "update", "cancel"])
def test_task_methods_require_the_capability(method):
    extension = MapSmithTasksExtension()
    with pytest.raises(MCPError) as refused:
        anyio.run(getattr(extension, method), SimpleNamespace(meta=None), _params(method, str(JOB_ID)))
    assert refused.value.code == -32021
    assert refused.value.data["requiredCapabilities"]["extensions"] == {TASKS_EXTENSION: {}}


@pytest.mark.parametrize("method", ["get", "update", "cancel"])
@pytest.mark.parametrize("job_id", ["not-a-uuid", str(uuid.uuid4())])
def test_task_methods_reject_unknown_ids(method, job_id, postgres_url, tmp_path, monkeypatch):
    _accepted_job(postgres_url, tmp_path, monkeypatch)
    extension = MapSmithTasksExtension()
    with pytest.raises(MCPError) as missing:
        anyio.run(getattr(extension, method), _capable(), _params(method, job_id))
    assert missing.value.code == -32602


@pytest.mark.parametrize("method", ["get", "update", "cancel"])
def test_task_methods_cannot_cross_workspace_namespaces(method, postgres_url, tmp_path, monkeypatch):
    accepted = _accepted_job(postgres_url, tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(other))
    extension = MapSmithTasksExtension()

    with pytest.raises(MCPError) as refused:
        anyio.run(getattr(extension, method), _capable(), _params(method, str(accepted.job_id)))
    assert refused.value.code == -32602

    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    assert anyio.run(extension.get, _capable(), TaskIdParams(taskId=str(accepted.job_id))).status == "working"


def test_get_update_and_cancel_use_the_durable_job(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted_job(postgres_url, tmp_path, monkeypatch)
    extension = MapSmithTasksExtension()
    job_id = str(accepted.job_id)

    working = anyio.run(extension.get, _capable(), TaskIdParams(taskId=job_id))
    assert working.status == "working"
    assert working.task_id == job_id

    acknowledged = anyio.run(extension.update, _capable(), _params("update", job_id))
    assert acknowledged.result_type == "complete"
    assert anyio.run(extension.get, _capable(), TaskIdParams(taskId=job_id)).status == "working"

    first = anyio.run(extension.cancel, _capable(), TaskIdParams(taskId=job_id))
    second = anyio.run(extension.cancel, _capable(), TaskIdParams(taskId=job_id))
    assert first.result_type == second.result_type == "complete"
    assert anyio.run(extension.get, _capable(), TaskIdParams(taskId=job_id)).status == "cancelled"


def _tool_params(name="run_operation", mode="async"):
    return CallToolRequestParams(name=name, arguments={"execution_mode": mode})


def _accepted_tool_result():
    return CallToolResult(content=[], structured_content={"job_id": str(JOB_ID), "status": "queued"})


@pytest.mark.parametrize("tool", ["run_operation", "execute_plan"])
def test_accepted_async_calls_create_stable_tasks(tool, monkeypatch):
    monkeypatch.setattr(tasks_module, "_job", lambda job_id: _view())
    extension = MapSmithTasksExtension()
    calls = 0

    async def call_next(ctx):
        nonlocal calls
        calls += 1
        return _accepted_tool_result()

    result = anyio.run(extension.intercept_tool_call, _tool_params(tool), _capable(), call_next)

    assert calls == 1
    assert result["resultType"] == "task"
    assert result["taskId"] == str(JOB_ID)
    assert result["status"] == "working"
    assert "ttlMs" in result and result["ttlMs"] is None


def test_replayed_terminal_job_returns_its_current_task_state(monkeypatch):
    view = _view(JobState.SUCCEEDED, result={"ran": True, "operation": "buffer_layer"})
    monkeypatch.setattr(tasks_module, "_job", lambda job_id: view)
    extension = MapSmithTasksExtension()

    async def call_next(ctx):
        return _accepted_tool_result()

    result = anyio.run(extension.intercept_tool_call, _tool_params(), _capable(), call_next)
    assert result["resultType"] == "task"
    assert result["status"] == "completed"
    assert "result" not in result


@pytest.mark.parametrize(
    ("tool", "mode", "capable", "protocol", "accepted"),
    [
        ("run_operation", "sync", True, "2026-07-28", True),
        ("server_info", "async", True, "2026-07-28", True),
        ("run_operation", "async", False, "2026-07-28", True),
        ("run_operation", "async", True, "2025-11-25", True),
        ("run_operation", "async", True, "2026-07-28", False),
    ],
)
def test_other_tool_calls_pass_through_unchanged(tool, mode, capable, protocol, accepted):
    extension = MapSmithTasksExtension()
    expected = _accepted_tool_result() if accepted else CallToolResult(content=[], structured_content={"ran": False})
    ctx = SimpleNamespace(
        meta={CLIENT_CAPABILITIES_META_KEY: {"extensions": {TASKS_EXTENSION: {}}}} if capable else None,
        protocol_version=protocol,
    )
    calls = 0

    async def call_next(ctx):
        nonlocal calls
        calls += 1
        return expected

    result = anyio.run(extension.intercept_tool_call, _tool_params(tool, mode), ctx, call_next)
    assert result is expected
    assert calls == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_server_registers_tasks_only_in_durable_mode(enabled):
    root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    env["MAPSMITH_DURABLE_JOBS"] = "1" if enabled else "0"
    completed = subprocess.run(
        [sys.executable, "-c", "from mapsmith import server; print(','.join(server.mcp.extensions))"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert (TASKS_EXTENSION in completed.stdout.split()) is enabled
