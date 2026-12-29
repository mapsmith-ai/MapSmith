"""Cooperative lease, cancellation and staging context for durable executions."""

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .models import Claim, JobError
from .store import heartbeat


class JobCancelled(Exception):
    """The caller cancelled the job before this checkpoint."""


@dataclass
class JobContext:
    claim: Claim
    ipc_dir: str | None = None
    _mapping: dict[str, str] | None = field(default=None, init=False)

    def _raise_for_state(self, state: str) -> None:
        if state == "lost":
            raise JobError("JOB_LEASE_LOST", "the worker no longer owns this job")
        if state == "cancel_requested":
            raise JobCancelled()

    def checkpoint(self) -> None:
        if self.ipc_dir is None:
            self._raise_for_state(heartbeat(self.claim))
            return
        directory = Path(self.ipc_dir)
        directory.mkdir(parents=True, exist_ok=True)
        checkpoint = uuid.uuid4().hex
        request = directory / f"{checkpoint}.request"
        response = directory / f"{checkpoint}.response"
        temporary = directory / f"{checkpoint}.tmp"
        temporary.write_text("{}", encoding="utf-8")
        os.replace(temporary, request)
        deadline = time.monotonic() + max(60, self.claim.lease_seconds * 2)
        while not response.exists():
            if time.monotonic() >= deadline:
                raise JobError("JOB_SUPERVISION_LOST", "the parent worker stopped answering checkpoints")
            time.sleep(0.05)
        state = json.loads(response.read_text(encoding="utf-8"))["state"]
        response.unlink(missing_ok=True)
        request.unlink(missing_ok=True)
        self._raise_for_state(state)

    def _path_mapping(self) -> dict[str, str]:
        if self._mapping is None:
            from .artifacts import _reservations

            self._mapping = {
                final: template.replace("{attempt}", str(self.claim.attempt))
                for logical, final, template, kind in _reservations(self.claim)
            }
        return self._mapping

    def map_arguments(self, value):
        from .artifacts import canonical_dataset_path

        if isinstance(value, dict):
            return {key: self.map_arguments(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.map_arguments(item) for item in value]
        if isinstance(value, str):
            try:
                canonical = canonical_dataset_path(value, self.claim.workspace)
            except (JobError, ValueError, OSError):
                return value
            return self._path_mapping().get(canonical, value)
        return value

    def journal_step(self, record: dict) -> None:
        from ..provenance import dataset_sha256

        entry = dict(record)
        output = entry.get("output")
        if isinstance(output, str) and Path(output).exists():
            entry["output_sha256"] = dataset_sha256(output)
        directory = _attempt_journal(self.claim)
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"{record['id']}.json"
        temporary = directory / f".{record['id']}.{uuid.uuid4().hex}.tmp"
        temporary.write_text(json.dumps(entry, default=str), encoding="utf-8")
        os.replace(temporary, destination)


def _attempt_journal(claim: Claim) -> Path:
    return (
        Path(claim.workspace)
        / ".mapsmith"
        / "jobs"
        / str(claim.job_id)
        / "attempts"
        / str(claim.attempt)
        / "journal"
    )
