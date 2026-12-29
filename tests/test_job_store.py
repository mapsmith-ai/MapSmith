"""Canonical requests, idempotent enqueue and public job views."""

import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from mapsmith.jobs.models import EnqueueRequest, JobState
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import JobError, canonical_request, enqueue, get, request_sha256


def _request(workspace, key="client-1", distance=10):
    return EnqueueRequest(
        namespace="test",
        operation="buffer_layer",
        request={
            "input_path": str(workspace / "input.parquet"),
            "distance_meters": distance,
            "output_path": str(workspace / "out.parquet"),
        },
        idempotency_key=key,
        workspace=str(workspace),
        output_paths=[str(workspace / "out.parquet")],
        created_with_version="0.16.0",
    )


def test_canonical_request_is_stable_and_excludes_transport_controls(tmp_path):
    request = _request(tmp_path)
    raw = canonical_request(request)
    assert raw == json.dumps(
        {
            "operation": "buffer_layer",
            "request": request.request,
            "request_version": 1,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    assert request_sha256(request) == hashlib.sha256(raw).hexdigest()
    changed_key = _request(tmp_path, key="another-client")
    assert request_sha256(changed_key) == request_sha256(request)


def test_enqueue_replay_and_conflict(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    first = _request(tmp_path)

    accepted = enqueue(first)
    assert accepted.status is JobState.QUEUED
    assert accepted.attempt == 0
    assert accepted.max_attempts == 3
    assert accepted.result is None
    assert accepted.error is None

    replay = enqueue(first)
    assert replay.job_id == accepted.job_id

    with pytest.raises(JobError) as conflict:
        enqueue(_request(tmp_path, distance=20))
    assert conflict.value.code == "IDEMPOTENCY_KEY_REUSED"


def test_job_view_carries_the_operation_and_update_time(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    request = _request(tmp_path)
    accepted = enqueue(request)

    view = get("test", accepted.job_id)
    assert view.operation == "buffer_layer"
    assert view.created_at is not None
    assert view.updated_at == view.created_at

    import psycopg

    with psycopg.connect(postgres_url) as conn:
        conn.execute(
            "UPDATE mapsmith_jobs SET updated_at=updated_at+interval '1 second' WHERE id=%s",
            (accepted.job_id,),
        )
    assert get("test", accepted.job_id).updated_at > view.updated_at


def test_unknown_job_has_a_stable_error(postgres_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    with pytest.raises(JobError) as missing:
        get("test", uuid.uuid4())
    assert missing.value.code == "JOB_NOT_FOUND"


@pytest.mark.parametrize("operation", ["run_sql", "describe_dataset"])
def test_unsupported_operations_do_not_create_jobs(postgres_url, tmp_path, monkeypatch, operation):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    request = _request(tmp_path)
    request.operation = operation
    if operation == "describe_dataset":
        request.output_paths = []
    with pytest.raises(JobError) as refused:
        enqueue(request)
    assert refused.value.code == "DURABLE_OPERATION_UNSUPPORTED"
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute("SELECT count(*) FROM mapsmith_jobs").fetchone()[0] == 0


def test_concurrent_replay_returns_one_job(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    request = _request(tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted = list(pool.map(enqueue, [request, request]))

    assert accepted[0].job_id == accepted[1].job_id
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute("SELECT count(*) FROM mapsmith_jobs").fetchone()[0] == 1
