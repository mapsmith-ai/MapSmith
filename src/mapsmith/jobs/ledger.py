"""Best-effort synchronous ledger, with strict reservations in durable mode."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from typing import Any

from ..provenance import redact_secrets

_DDL = """
CREATE TABLE IF NOT EXISTS mapsmith_jobs (
    id UUID PRIMARY KEY,
    operation TEXT NOT NULL,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT,
    artifact TEXT,
    manifest JSONB,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
"""

_schema_ready = False


def _connect():
    url = os.environ.get("DATABASE_URL")
    if not url:
        return None
    try:
        import psycopg
    except ImportError:
        return None
    try:
        return psycopg.connect(url, autocommit=True)
    except Exception:  # noqa: BLE001 — the legacy ledger must never take the server down
        return None


def _ensure_schema(conn) -> None:
    global _schema_ready
    if not _schema_ready:
        conn.execute(_DDL)
        _schema_ready = True


def _durable_connection():
    from .db import load_psycopg

    psycopg = load_psycopg()
    url = os.environ.get("DATABASE_URL")
    if not url:
        from .models import JobError

        raise JobError("ASYNC_REQUIRES_DATABASE", "durable reservations require DATABASE_URL")
    return psycopg.connect(url)


@contextmanager
def _durable_job(operation: str, params: dict[str, Any], output_paths: list[str], workspace_path: str):
    from .artifacts import reserve_outputs
    from .models import EnqueueRequest, JobError
    from .schema import current_version
    from .service import require_durable_config

    conn = _durable_connection()
    namespace = require_durable_config(workspace_path)
    job_id = str(uuid.uuid4())
    try:
        current_version(conn)
        conn.execute(
            "INSERT INTO mapsmith_jobs (id, operation, params, status) VALUES (%s, %s, %s, 'running')",
            (job_id, operation, json.dumps(redact_secrets(params), default=str)),
        )
        reserve_outputs(
            conn,
            EnqueueRequest(
                namespace=namespace,
                operation=operation,
                request=params,
                idempotency_key="",
                workspace=workspace_path,
                output_paths=output_paths,
                created_with_version="durable-sync",
            ),
            job_id,
        )
        result: dict[str, Any] = {}
        try:
            yield job_id, result
        except Exception as exc:
            conn.execute(
                "UPDATE mapsmith_jobs SET status='failed', error=%s, finished_at=now() WHERE id=%s",
                (redact_secrets(str(exc))[:2000], job_id),
            )
            conn.commit()
            raise
        succeeded = result.get("ran", result.get("executed", True)) is not False
        conn.execute(
            "UPDATE mapsmith_jobs SET status=%s, artifact=%s, error=%s, finished_at=now() WHERE id=%s",
            (
                "succeeded" if succeeded else "failed",
                result.get("output"),
                None if succeeded else result.get("reason", "operation failed"),
                job_id,
            ),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        if isinstance(exc, JobError):
            raise
        import psycopg.errors

        if isinstance(exc, psycopg.errors.UniqueViolation):
            raise JobError(
                "OUTPUT_RESERVED", "an output or one of its sidecars is reserved by another job"
            ) from None
        raise
    finally:
        try:
            conn.rollback()
            conn.execute(
                "UPDATE mapsmith_job_outputs SET state='released', updated_at=now() "
                "WHERE job_id=%s AND state <> 'published'",
                (job_id,),
            )
            conn.commit()
        finally:
            conn.close()


@contextmanager
def job(
    operation: str,
    params: dict[str, Any],
    *,
    output_paths: list[str] | None = None,
    workspace_path: str | None = None,
):
    """Record a tool execution, reserving outputs for the whole durable write."""
    if output_paths is not None:
        with _durable_job(operation, params, output_paths, workspace_path or "") as durable:
            yield durable
        return
    conn = _connect()
    job_id = str(uuid.uuid4())
    if conn is not None:
        _ensure_schema(conn)
        conn.execute(
            "INSERT INTO mapsmith_jobs (id, operation, params) VALUES (%s, %s, %s)",
            (job_id, operation, json.dumps(redact_secrets(params), default=str)),
        )
    try:
        result: dict[str, Any] = {}
        yield job_id, result
    except Exception as exc:
        if conn is not None:
            conn.execute(
                "UPDATE mapsmith_jobs SET status='failed', error=%s, finished_at=now() WHERE id=%s",
                (redact_secrets(str(exc))[:2000], job_id),
            )
            conn.close()
        raise
    if conn is not None:
        conn.execute(
            "UPDATE mapsmith_jobs SET status='succeeded', artifact=%s, finished_at=now() WHERE id=%s",
            (result.get("output"), job_id),
        )
        conn.close()
