"""Postgres-backed worker supervising spawned durable attempts."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from .artifacts import load_seal, publish, seal_is_valid
from .models import Claim, JobError, JobState, TerminalOutcome
from .store import (
    _connect,
    claim,
    finish,
    get_job,
    heartbeat,
    recover_expired,
    schedule_retry,
)


@dataclass
class WorkerConfig:
    worker_id: str
    namespace: str | None = None
    lease_seconds: float = 60
    heartbeat_seconds: float = 20
    poll_seconds: float = 1
    retry_delay_seconds: float = 1
    cancel_grace_seconds: float = 5
    execution_timeout_seconds: float | None = None
    once: bool = False

    @classmethod
    def from_env(cls, *, once: bool = False) -> WorkerConfig:
        timeout = os.environ.get("MAPSMITH_WORKER_EXECUTION_TIMEOUT_SECONDS")
        return cls(
            worker_id=os.environ.get("MAPSMITH_WORKER_ID", str(uuid.uuid4())),
            namespace=os.environ.get("MAPSMITH_WORKER_NAMESPACE") or None,
            lease_seconds=float(os.environ.get("MAPSMITH_WORKER_LEASE_SECONDS", "60")),
            heartbeat_seconds=float(os.environ.get("MAPSMITH_WORKER_HEARTBEAT_SECONDS", "20")),
            poll_seconds=float(os.environ.get("MAPSMITH_WORKER_POLL_SECONDS", "1")),
            retry_delay_seconds=float(os.environ.get("MAPSMITH_WORKER_RETRY_DELAY_SECONDS", "1")),
            cancel_grace_seconds=float(os.environ.get("MAPSMITH_WORKER_CANCEL_GRACE_SECONDS", "5")),
            execution_timeout_seconds=float(timeout) if timeout else None,
            once=once,
        )


def _attempt_root(claimed: Claim) -> Path:
    return (
        Path(claimed.workspace)
        / ".mapsmith"
        / "jobs"
        / str(claimed.job_id)
        / "attempts"
        / str(claimed.attempt)
    )


def _terminate_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=10)


def _service_ipc(claimed: Claim, directory: Path) -> str:
    for request in directory.glob("*.request"):
        state = heartbeat(claimed)
        response = request.with_suffix(".response")
        temporary = request.with_suffix(f".{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps({"state": state}), encoding="utf-8")
        os.replace(temporary, response)
        request.unlink(missing_ok=True)
        if state == "lost":
            return state
    return "running"


def _supervise(claimed: Claim, process: subprocess.Popen, config: WorkerConfig) -> str:
    ipc = _attempt_root(claimed) / "ipc"
    ipc.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    last_heartbeat = 0.0
    cancel_since: float | None = None
    while process.poll() is None:
        now = time.monotonic()
        if _service_ipc(claimed, ipc) == "lost":
            _terminate_tree(process)
            return "lost"
        if now - last_heartbeat >= config.heartbeat_seconds:
            state = heartbeat(claimed)
            last_heartbeat = now
            if state == "lost":
                _terminate_tree(process)
                return "lost"
            if state == "cancel_requested" and cancel_since is None:
                cancel_since = now
        if cancel_since is not None and now - cancel_since >= config.cancel_grace_seconds:
            _terminate_tree(process)
            return "cancelled"
        if config.execution_timeout_seconds is not None and now - started >= config.execution_timeout_seconds:
            _terminate_tree(process)
            return "timeout"
        time.sleep(min(config.poll_seconds, 0.1))
    return "exited"


def _finish_outcome(claimed: Claim, outcome: TerminalOutcome):
    view = finish(claimed, outcome)
    if view.status is JobState.CANCEL_REQUESTED and outcome.status is not JobState.CANCELLED:
        view = finish(
            claimed,
            TerminalOutcome(JobState.CANCELLED, result=outcome.result, error="job cancelled"),
        )
    return view


def _publish_and_finish(claimed: Claim) -> None:
    seal = load_seal(claimed)
    report = publish(claimed, seal)
    cancelled = bool(report.result.get("cancelled"))
    succeeded = not cancelled and bool(
        report.result.get("ran", report.result.get("executed", True))
    )
    status = JobState.CANCELLED if cancelled else JobState.SUCCEEDED if succeeded else JobState.FAILED
    _finish_outcome(
        claimed,
        TerminalOutcome(
            status,
            result=report.result,
            error=None if succeeded else report.result.get("reason", "durable execution failed"),
        ),
    )


def _handle_crash(claimed: Claim, config: WorkerConfig, error: str) -> None:
    with _connect() as conn:
        current = get_job(conn, claimed.namespace, claimed.job_id)
    if current is None or current.status in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}:
        return
    if current.status is JobState.CANCEL_REQUESTED:
        _finish_outcome(
            claimed,
            TerminalOutcome(JobState.CANCELLED, result={"ran": False, "cancelled": True}, error="job cancelled"),
        )
    elif claimed.attempt >= current.max_attempts:
        _finish_outcome(
            claimed,
            TerminalOutcome(JobState.FAILED, error="ATTEMPTS_EXHAUSTED"),
        )
    else:
        schedule_retry(claimed, error, config.retry_delay_seconds)


def _spawn_attempt(claimed: Claim, config: WorkerConfig) -> None:
    root = _attempt_root(claimed)
    root.mkdir(parents=True, exist_ok=True)
    spec = root / "attempt.json"
    spec.write_text(json.dumps({"claim": asdict(claimed)}, default=str), encoding="utf-8")
    with (root / "stdout.log").open("wb") as stdout, (root / "stderr.log").open("wb") as stderr:
        process = subprocess.Popen(
            [sys.executable, "-m", "mapsmith.jobs.attempt", str(spec)],
            cwd=claimed.workspace,
            env=os.environ.copy(),
            stdout=stdout,
            stderr=stderr,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        state = _supervise(claimed, process, config)
    if state == "lost":
        return
    if state == "cancelled":
        _finish_outcome(
            claimed,
            TerminalOutcome(JobState.CANCELLED, result={"ran": False, "cancelled": True}, error="job cancelled"),
        )
        return
    if seal_is_valid(claimed.workspace, claimed.job_id, claimed.attempt):
        _publish_and_finish(claimed)
        return
    _handle_crash(claimed, config, "ATTEMPT_TIMED_OUT" if state == "timeout" else "ATTEMPT_CRASHED")


def _run_claim(claimed: Claim, config: WorkerConfig) -> None:
    try:
        if claimed.phase == "publishing":
            _publish_and_finish(claimed)
        else:
            _spawn_attempt(claimed, config)
    except JobError as exc:
        if exc.code == "JOB_LEASE_LOST":
            return
        _finish_outcome(claimed, TerminalOutcome(JobState.FAILED, error=exc.code))
    except OSError as exc:
        _handle_crash(claimed, config, f"PUBLICATION_IO: {type(exc).__name__}")


def run_worker(config: WorkerConfig) -> None:
    while True:
        recover_expired()
        claimed = claim(config.worker_id, config.lease_seconds, namespace=config.namespace)
        if claimed is not None:
            _run_claim(claimed, config)
        if config.once:
            return
        if claimed is None:
            time.sleep(config.poll_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(prog="mapsmith-worker")
    parser.add_argument("--once", action="store_true", help="process at most one claim, then exit")
    arguments = parser.parse_args()
    run_worker(WorkerConfig.from_env(once=arguments.once))


if __name__ == "__main__":
    main()
