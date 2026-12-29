"""Fenced claims, cancellation races and recovery against real Postgres."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

psycopg = pytest.importorskip("psycopg")

from mapsmith.jobs.models import EnqueueRequest, JobState, TerminalOutcome
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import JobError, enqueue, request_cancel
from mapsmith.jobs.store import claim, finish, heartbeat, recover_expired, schedule_retry


def _request(workspace, key="client-1", namespace="test"):
    output = workspace / "out.parquet"
    return EnqueueRequest(
        namespace=namespace,
        operation="buffer_layer",
        request={"input_path": str(workspace / "input.parquet"), "output_path": str(output)},
        idempotency_key=key,
        workspace=str(workspace),
        output_paths=[str(output)],
        created_with_version="0.16.0",
    )


def _accepted(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    return enqueue(_request(tmp_path))


def test_claim_is_exclusive_and_carries_the_sealed_request(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    first = claim(uuid.uuid4(), 60, namespace="test")
    assert first is not None
    assert first.job_id == accepted.job_id
    assert first.attempt == 1
    assert first.request["output_path"] == str(tmp_path / "out.parquet")
    assert first.workspace == str(tmp_path)
    assert claim(uuid.uuid4(), 60, namespace="test") is None
    assert heartbeat(first) == "running"

    finished = finish(first, TerminalOutcome(JobState.SUCCEEDED, result={"ok": True}))
    assert finished.status is JobState.SUCCEEDED
    assert finished.result == {"ok": True}


def test_sealed_publishing_recovery_preserves_attempt(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    interrupted = claim(uuid.uuid4(), 60, namespace="test")
    assert interrupted is not None
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO mapsmith_job_attempts (
                job_id, attempt, worker_id, lease_token, phase, sealed_at
            ) VALUES (%s, %s, %s, %s, 'publishing', now())
            """,
            (accepted.job_id, interrupted.attempt, interrupted.worker_id, interrupted.lease_token),
        )
        conn.execute(
            "UPDATE mapsmith_jobs SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (accepted.job_id,),
        )

    assert recover_expired() == 1
    recovered = claim(uuid.uuid4(), 60, namespace="test")
    assert recovered is not None
    assert recovered.attempt == interrupted.attempt
    assert recovered.phase == "publishing"
    with psycopg.connect(postgres_url) as conn:
        assert conn.execute(
            "SELECT attempt FROM mapsmith_jobs WHERE id=%s", (accepted.job_id,)
        ).fetchone()[0] == interrupted.attempt


def test_stale_worker_cannot_heartbeat_or_finalize(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    stale = claim(uuid.uuid4(), 60, namespace="test")
    assert stale is not None
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("UPDATE mapsmith_jobs SET lease_token=lease_token+1 WHERE id=%s", (accepted.job_id,))
    assert heartbeat(stale) == "lost"
    outcome = finish(stale, TerminalOutcome(JobState.SUCCEEDED, result={"stale": True}))
    assert outcome.status is JobState.RUNNING
    assert outcome.result is None


def test_cancel_before_claim_wins(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    cancelled = request_cancel("test", accepted.job_id)
    assert cancelled.status is JobState.CANCELLED
    assert claim(uuid.uuid4(), 60, namespace="test") is None


def test_cancel_during_execution_prevents_late_success_and_recovers(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    claimed = claim(uuid.uuid4(), 60, namespace="test")
    assert claimed is not None
    requested = request_cancel("test", accepted.job_id)
    assert requested.status is JobState.CANCEL_REQUESTED
    assert heartbeat(claimed) == "cancel_requested"

    late = finish(claimed, TerminalOutcome(JobState.SUCCEEDED, result={"late": True}))
    assert late.status is JobState.CANCEL_REQUESTED
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE mapsmith_jobs SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (accepted.job_id,),
        )
    assert recover_expired() == 1
    assert request_cancel("test", accepted.job_id).status is JobState.CANCELLED


def test_retry_wait_can_be_cancelled(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    claimed = claim(uuid.uuid4(), 60, namespace="test")
    assert claimed is not None
    waiting = schedule_retry(claimed, "temporary crash", 1)
    assert waiting.status is JobState.RETRY_WAIT
    assert request_cancel("test", accepted.job_id).status is JobState.CANCELLED


def test_retry_exhaustion_is_terminal(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    claimed = claim(uuid.uuid4(), 60, namespace="test")
    assert claimed is not None
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("UPDATE mapsmith_jobs SET max_attempts=1 WHERE id=%s", (accepted.job_id,))
        conn.execute(
            "UPDATE mapsmith_jobs SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (accepted.job_id,),
        )
    assert recover_expired() == 1
    failed = request_cancel("test", accepted.job_id)
    assert failed.status is JobState.FAILED
    assert "ATTEMPTS_EXHAUSTED" in failed.error


def test_namespaces_do_not_claim_each_others_work(postgres_url, tmp_path, monkeypatch):
    _accepted(postgres_url, tmp_path, monkeypatch)
    other = _request(tmp_path, key="other", namespace="other")
    enqueue(other)
    claimed = claim(uuid.uuid4(), 60, namespace="other")
    assert claimed is not None
    assert claimed.namespace == "other"
    assert claim(uuid.uuid4(), 60, namespace="test") is not None


def test_cancel_and_success_have_one_terminal_winner(postgres_url, tmp_path, monkeypatch):
    accepted = _accepted(postgres_url, tmp_path, monkeypatch)
    claimed = claim(uuid.uuid4(), 60, namespace="test")
    assert claimed is not None
    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelling = pool.submit(request_cancel, "test", accepted.job_id)
        succeeding = pool.submit(
            finish, claimed, TerminalOutcome(JobState.SUCCEEDED, result={"ran": True})
        )
        cancelling.result()
        succeeding.result()

    current = request_cancel("test", accepted.job_id)
    if current.status is JobState.CANCEL_REQUESTED:
        current = finish(claimed, TerminalOutcome(JobState.CANCELLED, error="job cancelled"))
    assert current.status in {JobState.SUCCEEDED, JobState.CANCELLED}
    if current.status is JobState.CANCELLED:
        assert current.result is None
    else:
        assert current.result == {"ran": True}


def test_unknown_cancel_has_stable_error(postgres_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    with pytest.raises(JobError) as missing:
        request_cancel("test", uuid.uuid4())
    assert missing.value.code == "JOB_NOT_FOUND"
