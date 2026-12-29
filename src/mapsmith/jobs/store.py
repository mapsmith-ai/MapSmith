"""SQL persistence for durable jobs; no geoprocessing imports belong here."""

from __future__ import annotations

from .models import JobState, JobView

_COLUMNS = """
id, status, attempt, max_attempts, result, error, created_at, started_at, finished_at, run_at
"""


def _view(row) -> JobView:
    return JobView(
        job_id=row[0],
        status=JobState(row[1]),
        attempt=row[2],
        max_attempts=row[3],
        result=row[4],
        error=row[5],
        created_at=row[6],
        started_at=row[7],
        finished_at=row[8],
        retry_at=row[9],
    )


def insert_job(conn, request, job_id, request_hash: str) -> None:
    import json

    conn.execute(
        """
        INSERT INTO mapsmith_jobs (
            id, namespace, operation, idempotency_key, request_sha256, request_version,
            request, status, created_with_version
        ) VALUES (%s, %s, %s, %s, %s, 1, %s, 'queued', %s)
        """,
        (
            job_id,
            request.namespace,
            request.operation,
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
