"""SQL persistence for durable jobs; no geoprocessing imports belong here."""

from __future__ import annotations

import os

from .models import Claim, JobError, JobState, JobView, TerminalOutcome

_COLUMNS = """
id, status, attempt, max_attempts, result, error, created_at, started_at, finished_at, run_at, cancel_requested_at,
operation, updated_at
"""


def _view(row) -> JobView:
    status = JobState(row[1])
    if row[10] is not None and status not in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}:
        status = JobState.CANCEL_REQUESTED
    return JobView(
        job_id=row[0],
        operation=row[11],
        status=status,
        attempt=row[2],
        max_attempts=row[3],
        result=row[4],
        error=row[5],
        created_at=row[6],
        started_at=row[7],
        finished_at=row[8],
        updated_at=row[12],
        retry_at=row[9],
    )


def insert_job(conn, request, job_id, request_hash: str) -> None:
    import json

    conn.execute(
        """
        INSERT INTO mapsmith_jobs (
            id, namespace, operation, workspace, idempotency_key, request_sha256, request_version,
            request, status, created_with_version
        ) VALUES (%s, %s, %s, %s, %s, %s, 1, %s, 'queued', %s)
        """,
        (
            job_id,
            request.namespace,
            request.operation,
            request.workspace,
            request.idempotency_key,
            request_hash,
            json.dumps(request.request),
            request.created_with_version,
        ),
    )


def find_by_key(conn, namespace: str, key: str):
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM mapsmith_jobs WHERE namespace=%s AND idempotency_key=%s",
        (namespace, key),
    ).fetchone()
    return _view(row) if row else None


def get_job(conn, namespace: str, job_id):
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM mapsmith_jobs WHERE namespace=%s AND id=%s",
        (namespace, job_id),
    ).fetchone()
    return _view(row) if row else None


def _connect():
    from .db import load_psycopg

    psycopg = load_psycopg()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise JobError("ASYNC_REQUIRES_DATABASE", "durable execution requires DATABASE_URL")
    return psycopg.connect(url)


def _verify(conn) -> None:
    from .schema import current_version

    current_version(conn)


def claim(worker_id, lease_seconds, *, namespace: str | None = None) -> Claim | None:
    """Atomically claim one eligible job, preserving a sealed publishing attempt."""
    recover_expired()
    with _connect() as conn:
        _verify(conn)
        with conn.transaction():
            row = conn.execute(
                """
                SELECT id, namespace, request, operation, workspace, request_version, attempt
                FROM mapsmith_jobs
                WHERE status IN ('queued', 'retry_wait')
                  AND run_at <= now() AND cancel_requested_at IS NULL
                  AND request_version = '1' AND request IS NOT NULL AND workspace <> ''
                  AND (%s::text IS NULL OR namespace=%s)
                ORDER BY created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """,
                (namespace, namespace),
            ).fetchone()
            if row is None:
                return None
            job_id, job_namespace, request, operation, workspace, request_version, previous_attempt = row
            attempt_row = conn.execute(
                "SELECT phase, sealed_at FROM mapsmith_job_attempts WHERE job_id=%s AND attempt=%s",
                (job_id, previous_attempt),
            ).fetchone()
            resume_publishing = bool(
                attempt_row and attempt_row[0] == "publishing" and attempt_row[1] is not None
            )
            if not resume_publishing:
                from .artifacts import seal_is_valid

                resume_publishing = seal_is_valid(workspace, job_id, previous_attempt)
            conn.execute(
                """
                UPDATE mapsmith_jobs
                SET status='running', lease_owner=%s, lease_token=lease_token+1,
                    lease_expires_at=now()+make_interval(secs => %s), heartbeat_at=now(),
                    started_at=COALESCE(started_at, now()), attempt=attempt+%s, updated_at=now()
                WHERE id=%s
                """,
                (worker_id, lease_seconds, 0 if resume_publishing else 1, job_id),
            )
            updated = conn.execute(
                "SELECT attempt, lease_token FROM mapsmith_jobs WHERE id=%s", (job_id,)
            ).fetchone()
            attempt, token = updated
            phase = "publishing" if resume_publishing else "executing"
            return Claim(
                job_id=job_id,
                namespace=job_namespace,
                worker_id=worker_id,
                lease_token=token,
                lease_seconds=lease_seconds,
                attempt=attempt,
                operation=operation,
                request=request,
                workspace=workspace,
                request_version=request_version,
                phase=phase,
            )


def heartbeat(claim: Claim) -> str:
    with _connect() as conn:
        _verify(conn)
        row = conn.execute(
            """
            UPDATE mapsmith_jobs
            SET heartbeat_at=now(), lease_expires_at=now()+make_interval(secs => %s), updated_at=now()
            WHERE id=%s AND lease_owner=%s AND lease_token=%s
              AND status IN ('running', 'cancel_requested')
            RETURNING status, cancel_requested_at
            """,
            (claim.lease_seconds, claim.job_id, claim.worker_id, claim.lease_token),
        ).fetchone()
        if row is None:
            return "lost"
        return "cancel_requested" if row[1] is not None else "running"


def schedule_retry(claim: Claim, error: str, delay_seconds: float) -> JobView:
    with _connect() as conn:
        _verify(conn)
        with conn.transaction():
            row = conn.execute(
                "SELECT cancel_requested_at FROM mapsmith_jobs WHERE id=%s FOR UPDATE",
                (claim.job_id,),
            ).fetchone()
            if row is None:
                raise JobError("JOB_NOT_FOUND", "the claimed job does not exist")
            if row[0] is None:
                conn.execute(
                    """
                    UPDATE mapsmith_jobs
                    SET status='retry_wait', run_at=now()+make_interval(secs => %s),
                        error=%s, lease_owner=NULL, lease_expires_at=NULL, updated_at=now()
                    WHERE id=%s AND lease_owner=%s AND lease_token=%s
                      AND status IN ('running', 'cancel_requested')
                    """,
                    (delay_seconds, error, claim.job_id, claim.worker_id, claim.lease_token),
                )
            current = get_job(conn, claim.namespace, claim.job_id)
            assert current is not None
            return current


def _release_unused_outputs(conn, job_id) -> None:
    conn.execute(
        "UPDATE mapsmith_job_outputs SET state='released', updated_at=now() "
        "WHERE job_id=%s AND state <> 'published'",
        (job_id,),
    )


def finish(claim: Claim, outcome: TerminalOutcome) -> JobView:
    from psycopg.types.json import Jsonb

    if outcome.status not in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}:
        raise JobError("INVALID_JOB_OUTCOME", "job outcome must be terminal")
    with _connect() as conn:
        _verify(conn)
        with conn.transaction():
            row = conn.execute(
                """
                SELECT status, cancel_requested_at FROM mapsmith_jobs
                WHERE id=%s FOR UPDATE
                """,
                (claim.job_id,),
            ).fetchone()
            if row is None:
                raise JobError("JOB_NOT_FOUND", "the claimed job does not exist")
            if JobState(row[0]) in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}:
                current = get_job(conn, claim.namespace, claim.job_id)
                assert current is not None
                return current
            if row[1] is not None and outcome.status is not JobState.CANCELLED:
                current = get_job(conn, claim.namespace, claim.job_id)
                assert current is not None
                return current
            updated = conn.execute(
                """
                UPDATE mapsmith_jobs
                SET status=%s, result=%s, error=%s, diagnostics=%s, finished_at=now(),
                    updated_at=now(), lease_owner=NULL, lease_expires_at=NULL
                WHERE id=%s AND lease_owner=%s AND lease_token=%s
                  AND (%s <> 'succeeded' OR cancel_requested_at IS NULL)
                """,
                (
                    outcome.status.value,
                    Jsonb(outcome.result) if outcome.result is not None else None,
                    outcome.error,
                    outcome.diagnostics,
                    claim.job_id,
                    claim.worker_id,
                    claim.lease_token,
                    outcome.status.value,
                ),
            )
            if updated.rowcount == 1:
                _release_unused_outputs(conn, claim.job_id)
            current = get_job(conn, claim.namespace, claim.job_id)
            assert current is not None
            return current


def recover_expired() -> int:
    """Recover expired active leases without rerunning sealed publishing work."""
    with _connect() as conn:
        _verify(conn)
        recovered = 0
        with conn.transaction():
            rows = list(
                conn.execute(
                    """
                    SELECT j.id, j.attempt, j.max_attempts, j.cancel_requested_at, j.workspace,
                           a.phase, a.sealed_at
                    FROM mapsmith_jobs j
                    LEFT JOIN mapsmith_job_attempts a
                      ON a.job_id=j.id AND a.attempt=j.attempt
                    WHERE j.lease_expires_at <= now()
                      AND j.status IN ('running', 'cancel_requested')
                    FOR UPDATE OF j SKIP LOCKED
                    """
                )
            )
            from .artifacts import seal_is_valid

            for job_id, attempt, max_attempts, cancelled, workspace, phase, sealed_at in rows:
                if cancelled is not None:
                    conn.execute(
                        """
                        UPDATE mapsmith_jobs
                        SET status='cancelled', finished_at=now(), updated_at=now(),
                            lease_owner=NULL, lease_expires_at=NULL
                        WHERE id=%s
                        """,
                        (job_id,),
                    )
                    _release_unused_outputs(conn, job_id)
                elif (phase == "publishing" and sealed_at is not None) or seal_is_valid(
                    workspace, job_id, attempt
                ):
                    conn.execute(
                        """
                        UPDATE mapsmith_jobs
                        SET status='queued', run_at=now(), lease_owner=NULL,
                            lease_expires_at=NULL, updated_at=now()
                        WHERE id=%s
                        """,
                        (job_id,),
                    )
                elif attempt < max_attempts:
                    conn.execute(
                        """
                        UPDATE mapsmith_jobs
                        SET status='retry_wait', run_at=now()+make_interval(secs => 1),
                            error='LEASE_EXPIRED', lease_owner=NULL, lease_expires_at=NULL,
                            updated_at=now()
                        WHERE id=%s
                        """,
                        (job_id,),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE mapsmith_jobs
                        SET status='failed', error='ATTEMPTS_EXHAUSTED', finished_at=now(),
                            updated_at=now(), lease_owner=NULL, lease_expires_at=NULL
                        WHERE id=%s
                        """,
                        (job_id,),
                    )
                    _release_unused_outputs(conn, job_id)
                recovered += 1
        return recovered


def cancel_job(conn, namespace: str, job_id) -> JobView:
    with conn.transaction():
        row = conn.execute(
            "SELECT status FROM mapsmith_jobs WHERE namespace=%s AND id=%s FOR UPDATE",
            (namespace, job_id),
        ).fetchone()
        if row is None:
            raise JobError("JOB_NOT_FOUND", "the requested job does not exist")
        state = JobState(row[0])
        if state in {JobState.QUEUED, JobState.RETRY_WAIT}:
            conn.execute(
                """
                UPDATE mapsmith_jobs
                SET status='cancelled', cancel_requested_at=COALESCE(cancel_requested_at, now()),
                    finished_at=now(), updated_at=now(), lease_owner=NULL, lease_expires_at=NULL
                WHERE id=%s
                """,
                (job_id,),
            )
            _release_unused_outputs(conn, job_id)
        elif state not in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}:
            conn.execute(
                """
                UPDATE mapsmith_jobs
                SET cancel_requested_at=COALESCE(cancel_requested_at, now()), updated_at=now()
                WHERE id=%s
                """,
                (job_id,),
            )
        current = get_job(conn, namespace, job_id)
        assert current is not None
        return current
