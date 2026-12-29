"""Cooperative lease and cancellation checkpoints for durable executions."""

from dataclasses import dataclass

from .models import Claim, JobError
from .store import heartbeat


class JobCancelled(Exception):
    """The caller cancelled the job before this checkpoint."""


@dataclass(frozen=True)
class JobContext:
    claim: Claim

    def checkpoint(self) -> None:
        state = heartbeat(self.claim)
        if state == "lost":
            raise JobError("JOB_LEASE_LOST", "the worker no longer owns this job")
        if state == "cancel_requested":
            raise JobCancelled()
