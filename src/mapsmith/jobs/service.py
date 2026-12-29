"""Public durable-job service: canonical enqueue, replay, views and cancellation."""

from __future__ import annotations

import hashlib
import json
import os
import uuid

from .artifacts import reserve_outputs
from .models import EnqueueRequest, JobError
from .schema import current_version
from .store import cancel_job, find_by_key, get_job, insert_job


def canonical_request(request: EnqueueRequest) -> bytes:
    return json.dumps(
        {"operation": request.operation, "request": request.request, "request_version": 1},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def request_sha256(request: EnqueueRequest) -> str:
    return hashlib.sha256(canonical_request(request)).hexdigest()


def _connect():
    import psycopg

    url = os.environ.get("DATABASE_URL")
    if not url:
        raise JobError("ASYNC_REQUIRES_DATABASE", "asynchronous execution requires DATABASE_URL")
    return psycopg.connect(url)


def _check_eligible(request: EnqueueRequest) -> None:
    if not request.idempotency_key or len(request.idempotency_key) > 128:
        raise JobError(
            "IDEMPOTENCY_KEY_REQUIRED", "async execution requires a non-empty idempotency_key of at most 128 characters"
        )
    if request.operation == "execute_plan":
        if not request.output_paths:
            raise JobError(
                "DURABLE_OPERATION_UNSUPPORTED", "a durable plan must declare at least one output"
            )
        return
    from ..plans.registry import BINDINGS

    binding = BINDINGS.get(request.operation)
    if request.operation == "run_sql" or binding is None or binding.output_arg is None:
        raise JobError(
            "DURABLE_OPERATION_UNSUPPORTED",
            f"operation {request.operation!r} is not eligible for durable execution",
        )
    if not request.output_paths:
        raise JobError(
            "DURABLE_OPERATION_UNSUPPORTED", "durable execution requires a declared output"
        )


def enqueue(request: EnqueueRequest) -> object:
    _check_eligible(request)
    request_hash = request_sha256(request)
    job_id = uuid.uuid4()
    with _connect() as conn:
        current_version(conn)
        try:
            with conn.transaction():
                insert_job(conn, request, job_id, request_hash)
                reserve_outputs(conn, request, job_id)
        except Exception as exc:
            import psycopg.errors

            if isinstance(exc, JobError):
                raise
            if not isinstance(exc, psycopg.errors.UniqueViolation):
                raise
            existing = find_by_key(conn, request.namespace, request.idempotency_key)
            if existing is not None:
                stored = conn.execute(
                    "SELECT request_sha256 FROM mapsmith_jobs WHERE id=%s", (existing.job_id,)
                ).fetchone()[0]
                if stored == request_hash:
                    return existing
                raise JobError(
                    "IDEMPOTENCY_KEY_REUSED", "the idempotency key is already used by a different request"
                ) from None
            raise JobError(
                "OUTPUT_RESERVED", "an output or one of its sidecars is reserved by another job"
            ) from None
        accepted = get_job(conn, request.namespace, job_id)
        assert accepted is not None
        return accepted


def get(namespace: str, job_id) -> object:
    try:
        parsed = uuid.UUID(str(job_id))
    except ValueError:
        raise JobError("JOB_NOT_FOUND", "the requested job does not exist") from None
    with _connect() as conn:
        current_version(conn)
        found = get_job(conn, namespace, parsed)
        if found is None:
            raise JobError("JOB_NOT_FOUND", "the requested job does not exist")
        return found


def request_cancel(namespace: str, job_id) -> object:
    """Request cancellation without erasing the current execution phase."""
    try:
        parsed = uuid.UUID(str(job_id))
    except ValueError:
        raise JobError("JOB_NOT_FOUND", "the requested job does not exist") from None
    with _connect() as conn:
        current_version(conn)
        return cancel_job(conn, namespace, parsed)
