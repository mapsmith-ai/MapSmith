"""Shared models for durable asynchronous MapSmith jobs."""

from dataclasses import dataclass
from enum import StrEnum

from ..errors import DomainRuntimeError


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    CANCEL_REQUESTED = "cancel_requested"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class SchemaVersion:
    version: int
    checksum: str


class EnqueueRequest:
    """Internal durable request; transport controls are not part of its hash."""

    def __init__(
        self,
        *,
        namespace: str,
        operation: str,
        request: dict,
        idempotency_key: str,
        workspace: str,
        output_paths: list[str],
        created_with_version: str,
    ):
        self.namespace = namespace
        self.operation = operation
        self.request = request
        self.idempotency_key = idempotency_key
        self.workspace = workspace
        self.output_paths = output_paths
        self.created_with_version = created_with_version


@dataclass(frozen=True)
class JobView:
    job_id: object
    operation: str
    status: JobState
    attempt: int
    max_attempts: int
    result: dict | None
    error: str | None
    created_at: object
    started_at: object
    finished_at: object
    updated_at: object
    retry_at: object = None


class JobError(DomainRuntimeError):
    """Stable public durable-job refusal, without database internals."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class Claim:
    job_id: object
    namespace: str
    worker_id: object
    lease_token: int
    lease_seconds: int
    attempt: int
    operation: str
    request: dict
    workspace: str
    request_version: int
    phase: str = "executing"


@dataclass(frozen=True)
class TerminalOutcome:
    status: JobState
    result: dict | None = None
    error: str | None = None
    diagnostics: str | None = None
