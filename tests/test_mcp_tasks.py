"""Stable SEP-2663 wire models and their mapping from durable jobs."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from mcp.types import CLIENT_CAPABILITIES_META_KEY
from pydantic import ValidationError

from mapsmith.jobs.models import JobState, JobView
from mapsmith.mcp_tasks import (
    TASKS_EXTENSION,
    CreateStableTaskResult,
    GetStableTaskResult,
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
