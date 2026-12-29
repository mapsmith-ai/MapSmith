"""Postgres-backed worker supervising spawned durable attempts."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from ..plans.runner import seal_partial_attempt
from .artifacts import load_seal, publish, safe_attempt_root, seal_is_valid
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


def _attempt_root(claimed: Claim, *, create: bool = False) -> Path:
    return safe_attempt_root(claimed.workspace, claimed.job_id, claimed.attempt, create=create)


def _assign_windows_job(process: subprocess.Popen) -> None:
    import ctypes
    import ctypes.wintypes as wt

    class BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimit),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise JobError("PROCESS_SUPERVISION_FAILED", "could not create the attempt job object")
    try:
        information = ExtendedLimit()
        information.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(information), ctypes.sizeof(information)):
            raise JobError("PROCESS_SUPERVISION_FAILED", "could not enable kill-on-close")
        if not kernel.AssignProcessToJobObject(handle, process._handle):
            raise JobError("PROCESS_SUPERVISION_FAILED", "could not assign the attempt process")
    except Exception:
        kernel.CloseHandle(handle)
        raise
    process._mapsmith_job = handle
    process._mapsmith_kernel = kernel


def _terminate_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        handle = getattr(process, "_mapsmith_job", None)
        if handle:
            kernel = process._mapsmith_kernel
            kernel.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            kernel.TerminateJobObject(handle, 1)
            kernel.CloseHandle(handle)
            process._mapsmith_job = None
        elif process.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                cwd=os.path.dirname(sys.executable),
            )
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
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


def _finish_partial(claimed: Claim, status: JobState, error: str) -> None:
    raw = {
        "executed": False,
        "cancelled": status is JobState.CANCELLED,
        "reason": error,
    }
    seal = seal_partial_attempt(claimed, raw)
    report = publish(claimed, seal)
    _finish_outcome(claimed, TerminalOutcome(status, result=report.result, error=error))


def _handle_crash(claimed: Claim, config: WorkerConfig, error: str) -> None:
    with _connect() as conn:
        current = get_job(conn, claimed.namespace, claimed.job_id)
    if current is None or current.status in {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}:
        return
    if current.status is JobState.CANCEL_REQUESTED:
        _finish_partial(claimed, JobState.CANCELLED, "job cancelled")
    elif claimed.attempt >= current.max_attempts:
        _finish_partial(claimed, JobState.FAILED, "ATTEMPTS_EXHAUSTED")
    else:
        schedule_retry(claimed, error, config.retry_delay_seconds)


def _spawn_attempt(claimed: Claim, config: WorkerConfig) -> None:
    root = _attempt_root(claimed, create=True)
    spec = root / "attempt.json"
    spec.write_text(json.dumps({"claim": asdict(claimed)}, default=str), encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.attempt", str(spec)],
        cwd=claimed.workspace,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    try:
        if os.name == "nt":
            _assign_windows_job(process)
        state = _supervise(claimed, process, config)
    finally:
        _terminate_tree(process)
    if state == "lost":
        return
    if state == "cancelled":
        _finish_partial(claimed, JobState.CANCELLED, "job cancelled")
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
