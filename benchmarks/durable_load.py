"""Measure durable MapSmith jobs under concurrent, real MCP client load.

Run against a disposable PostgreSQL database:

    MAPSMITH_TEST_DATABASE_URL=postgresql://user@host/database \
        python benchmarks/durable_load.py --jobs 12 --report durable-load.json

The command creates and drops its own PostgreSQL schema and workspace. The gate
is correctness before a deadline declared in the configuration; throughput and
latency are observations, not thresholds chosen after the run.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import anyio
import geopandas as gpd
from mcp.client import Client
from mcp.client.extension import ClientExtension, ResultClaim
from mcp.client.stdio import StdioServerParameters
from mcp.types import CallToolResult
from shapely.geometry import Point

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from mapsmith.jobs.schema import migrate  # noqa: E402
from mapsmith.mcp_tasks import (  # noqa: E402
    CANCEL_TASK,
    GET_TASK,
    TASKS_EXTENSION,
    CreateStableTaskResult,
    TaskIdParams,
)
from mapsmith.provenance import dataset_sha256, sha256_of  # noqa: E402

TERMINAL = {"succeeded", "failed", "cancelled"}


@dataclass(frozen=True)
class LoadConfig:
    jobs: int = 12
    clients: int = 3
    workers: int = 2
    transport: str = "stdio"
    timeout_seconds: float = 300
    restart_worker: bool = True

    def __post_init__(self):
        if self.jobs < 4:
            raise ValueError("jobs must include queued/running cancellation, recovery and one ordinary job")
        if min(self.clients, self.workers) < 1:
            raise ValueError("clients and workers must be positive")
        if self.transport not in {"stdio", "http"}:
            raise ValueError("transport must be stdio or http")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")


async def _not_resolved(task, context):
    raise AssertionError("the load harness drives polling explicitly")


class _TasksClient(ClientExtension):
    identifier = TASKS_EXTENSION

    def claims(self):
        return [
            ResultClaim(result_type="task", model=CreateStableTaskResult, resolve=_not_resolved)
        ]


def _environment(database_url: str, workspace: Path) -> dict[str, str]:
    fixtures = ROOT / "tests" / "fixtures"
    bootstrap = workspace / ".load-bootstrap"
    bootstrap.mkdir(exist_ok=True)
    (bootstrap / "sitecustomize.py").write_text(
        f"import sys;sys.path.insert(0, {str(fixtures)!r});"
        "import job_controlled_engine;job_controlled_engine.install()\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": os.pathsep.join((str(bootstrap), str(ROOT / "src"))),
            "DATABASE_URL": database_url,
            "MAPSMITH_DURABLE_JOBS": "1",
            "MAPSMITH_WORKSPACE": str(workspace),
            "MAPSMITH_WORKER_POLL_SECONDS": "0.05",
            "MAPSMITH_WORKER_HEARTBEAT_SECONDS": "0.2",
            "MAPSMITH_WORKER_LEASE_SECONDS": "5",
            "MAPSMITH_WORKER_RETRY_DELAY_SECONDS": "0.05",
            "MAPSMITH_WORKER_CANCEL_GRACE_SECONDS": "0.2",
        }
    )
    return env


def _payload(result: CallToolResult) -> dict:
    payload = result.structured_content
    if payload is None:
        payload = json.loads("".join(item.text for item in result.content if hasattr(item, "text")))
    if set(payload) == {"result"}:
        return payload["result"]
    return payload


def _specifications(
    workspace: Path, source: Path, count: int, restart_worker: bool
) -> list[dict]:
    specifications = []
    for index in range(count):
        special_names = {0: "queued.parquet", 1: "hang.parquet", 2: "pause.parquet"}
        name = special_names.get(index, f"output-{index:04d}.parquet")
        if index == 2 and not restart_worker:
            name = "recovery-not-requested.parquet"
        output = workspace / name
        arguments = {
            "input_path": str(source),
            "distance_meters": 10 + index,
            "output_path": str(output),
        }
        operation = "execute_plan" if index >= 4 and index % 2 == 0 else "run_operation"
        if operation == "execute_plan":
            arguments = {
                "plan": {
                    "goal": f"durable load plan {index}",
                    "steps": [
                        {"id": "buffered", "operation": "buffer_layer", "arguments": arguments}
                    ],
                }
            }
        scenario = {
            0: "queued_cancel",
            1: "running_cancel",
            2: "worker_recovery",
        }.get(index, "ordinary")
        specifications.append(
            {
                "index": index,
                "key": f"load-{uuid.uuid4().hex}-{index}",
                "operation": operation,
                "arguments": arguments,
                "output": output,
                "expected": "cancelled" if index in {0, 1} else "succeeded",
                "scenario": scenario,
            }
        )
    return specifications


def _call_arguments(specification: dict, *, conflict: bool = False) -> dict:
    arguments = json.loads(json.dumps(specification["arguments"]))
    if specification["operation"] == "execute_plan":
        if conflict:
            arguments["plan"]["steps"][0]["arguments"]["distance_meters"] += 1000
        payload = {"plan": arguments["plan"]}
    else:
        if conflict:
            arguments["distance_meters"] += 1000
        payload = {"operation": "buffer_layer", "arguments": arguments}
    return {
        **payload,
        "execution_mode": "async",
        "idempotency_key": specification["key"],
    }


async def _create(client, mode: str, specification: dict, *, conflict: bool = False):
    name = specification["operation"]
    arguments = _call_arguments(specification, conflict=conflict)
    if mode == "stable":
        return await client.session.call_tool(name, arguments, allow_claimed=True)
    return await client.call_tool(name, arguments)


def _created_id(created, mode: str) -> str:
    if mode == "stable":
        if not isinstance(created, CreateStableTaskResult):
            raise AssertionError(f"stable task creation returned {type(created).__name__}")
        return created.task_id
    if created.is_error:
        raise AssertionError(f"enqueue failed: {created.model_dump_json()}")
    return _payload(created)["job_id"]


async def _cancel(client, mode: str, job_id: str):
    if mode == "stable":
        await client.request(CANCEL_TASK, TaskIdParams(taskId=job_id))
    else:
        result = await client.call_tool(
            "manage_job", {"action": "cancel", "job_id": job_id}
        )
        if result.is_error:
            raise AssertionError(result.model_dump_json())


async def _ordinary_view(client, job_id: str) -> dict:
    result = await client.call_tool("manage_job", {"action": "get", "job_id": job_id})
    if result.is_error:
        raise AssertionError(result.model_dump_json())
    return _payload(result)


async def _poll(client, mode: str, job_id: str, deadline: float) -> dict:
    while time.monotonic() < deadline:
        view = await _ordinary_view(client, job_id)
        if mode == "stable":
            task = await client.request(GET_TASK, TaskIdParams(taskId=job_id))
            confirmed = await _ordinary_view(client, job_id)
            expected_task_status = (
                {"succeeded": "completed", "failed": "completed", "cancelled": "cancelled"}.get(
                    confirmed["status"], "working"
                )
            )
            if task.status != expected_task_status:
                if view["status"] != confirmed["status"]:
                    await anyio.sleep(0.05)
                    continue
                raise AssertionError(
                    f"task/durable mismatch: {task.status} versus {confirmed['status']}"
                )
            view = confirmed
        if view["status"] in TERMINAL:
            return view
        await anyio.sleep(0.05)
    raise TimeoutError(f"job {job_id} did not finish before the declared deadline")


@asynccontextmanager
async def _client(env: dict[str, str], transport: str, mode: str, http_url: str | None):
    extensions = [_TasksClient()] if mode == "stable" else []
    protocol = "legacy" if mode == "legacy" else "2026-07-28"
    if transport == "stdio":
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mapsmith.server"],
            env=env,
            cwd=ROOT,
        )
        async with Client(
            parameters, mode=protocol, read_timeout_seconds=120, extensions=extensions
        ) as client:
            yield client
    else:
        async with Client(
            http_url, mode=protocol, read_timeout_seconds=120, extensions=extensions
        ) as client:
            yield client


def _posix_descendants(root_pid: int) -> list[int]:
    completed = subprocess.run(
        ["ps", "-eo", "pid=,ppid="],
        capture_output=True,
        text=True,
        check=True,
    )
    children: dict[int, list[int]] = {}
    for line in completed.stdout.splitlines():
        pid_text, parent_text = line.split()
        children.setdefault(int(parent_text), []).append(int(pid_text))
    found = []
    pending = list(children.get(root_pid, []))
    while pending:
        pid = pending.pop()
        found.append(pid)
        pending.extend(children.get(pid, []))
    return found


def _terminate(process: subprocess.Popen):
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            cwd=os.path.dirname(sys.executable),
        )
    else:
        descendants = _posix_descendants(process.pid)
        for pid in reversed(descendants):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            os.kill(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    except ProcessLookupError:
        pass
    log = getattr(process, "_load_log", None)
    if log is not None:
        log.close()


def _spawn_worker(env: dict[str, str], worker_id: str, log_directory: Path) -> subprocess.Popen:
    worker_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"mapsmith-load-{worker_id}"))
    worker_env = env | {"MAPSMITH_WORKER_ID": worker_uuid}
    log = (log_directory / f"{worker_id}-{uuid.uuid4().hex}.log").open("wb")
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.worker"],
        cwd=ROOT,
        env=worker_env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    process._load_log = log
    return process


@contextmanager
def _http_server(env: dict[str, str]):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server_env = env | {
        "MAPSMITH_TRANSPORT": "http",
        "MAPSMITH_HOST": "127.0.0.1",
        "MAPSMITH_PORT": str(port),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.server"],
        cwd=ROOT,
        env=server_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if process.poll() is not None:
                    raise RuntimeError("HTTP MCP server exited before becoming ready")
                time.sleep(0.05)
        else:
            raise TimeoutError("HTTP MCP server did not become ready")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        _terminate(process)


def _percentiles(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    nearest = ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]
    return {
        "count": len(values),
        "p50": round(statistics.median(ordered), 6),
        "p95": round(nearest, 6),
        "max": round(max(ordered), 6),
    }


def _database_state(database_url: str) -> tuple[dict[str, dict], dict]:
    import psycopg

    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT id, status, created_at, finished_at FROM mapsmith_jobs"
        ).fetchall()
        attempts = conn.execute("SELECT count(*) FROM mapsmith_job_attempts").fetchone()[0]
        retries = conn.execute(
            "SELECT coalesce(sum(greatest(attempt - 1, 0)), 0) FROM mapsmith_jobs"
        ).fetchone()[0]
    return {
        str(job_id): {
            "status": status,
            "created_at": created_at,
            "finished_at": finished_at,
        }
        for job_id, status, created_at, finished_at in rows
    }, {
        "publication_attempts": attempts,
        "retry_attempts": retries,
    }


def _redact(error: BaseException, database_url: str, workspace: Path) -> str:
    if isinstance(error, BaseExceptionGroup):
        return " | ".join(
            _redact(item, database_url, workspace) for item in error.exceptions
        )
    return type(error).__name__


def _artifact_errors(records: list[dict], workspace: Path) -> list[str]:
    errors = []
    for record in records:
        output = record["specification"]["output"]
        manifest = Path(str(output) + ".provenance.json")
        plan_manifest = Path(str(output) + ".plan.json")
        if record.get("status") == "cancelled":
            if any(path.exists() for path in (output, manifest, plan_manifest)):
                errors.append("UNEXPECTED_CANCELLED_ARTIFACT")
            continue
        if record.get("status") != "succeeded" or not output.is_file():
            errors.append("MISSING_EXPECTED_OUTPUT" if record.get("status") == "succeeded" else "MISSING_OR_INVALID_ARTIFACT")
            continue
        seal_path = (
            workspace / ".mapsmith" / "jobs" / str(record["job_id"]) / "attempts"
            / str(record["attempt"]) / "seal.json"
        )
        try:
            seal = json.loads(seal_path.read_text(encoding="utf-8"))
            artifacts = seal["artifacts"]
            members = [
                (Path(member["final_path"]), str(member["digest"]))
                for artifact in artifacts
                for member in artifact["members"]
            ]
        except (OSError, ValueError, KeyError, TypeError):
            errors.append("INVALID_ATTEMPT_SEAL")
            continue
        if any(not final.is_file() or sha256_of(final) != digest for final, digest in members):
            errors.append("SEAL_DIGEST_MISMATCH")
            continue
        expected_paths = {output.resolve(), manifest.resolve()}
        if record["specification"].get("operation") == "execute_plan":
            expected_paths.add(plan_manifest.resolve())
        member_paths = {path.resolve() for path, _ in members}
        if not expected_paths.issubset(member_paths):
            errors.append("MISSING_EXPECTED_OUTPUT")
            continue
        if not manifest.is_file():
            errors.append("MISSING_PROVENANCE")
            continue
        try:
            provenance = json.loads(manifest.read_text(encoding="utf-8"))
            documented = provenance["output"]["sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            errors.append("INVALID_PROVENANCE")
            continue
        if documented != dataset_sha256(output):
            errors.append("PROVENANCE_DIGEST_MISMATCH")
    return errors


def _make_report(
    config: LoadConfig,
    records: list[dict],
    replay_count: int,
    conflicts_rejected: int,
    collisions_preserved: int,
    restarts: int,
    duration: float,
    started_at: str,
    database_states: dict[str, str],
    attempt_stats: dict,
    errors: list[str],
    workspace: Path,
) -> dict:
    accepted = len(records)
    statuses = {status: sum(r.get("status") == status for r in records) for status in TERMINAL}
    unique_ids = len({r.get("job_id") for r in records})
    replays_match = all(r.get("job_id") in r.get("replay_ids", []) for r in records)
    states_match = all(
        database_states.get(r.get("job_id"), {}).get("status") == r.get("status")
        for r in records
    )
    artifact_errors = _artifact_errors(records, workspace)
    errors = [*errors, *artifact_errors]
    artifacts_valid = not artifact_errors
    digests_valid = not artifact_errors
    expected = {"succeeded": config.jobs - 2, "cancelled": 2, "failed": 0}
    recovered_jobs = sum(
        r.get("status") == "succeeded"
        and r["specification"]["scenario"] == "worker_recovery"
        and (r.get("attempt") or 0) >= 2
        for r in records
    )
    running_cancelled = all(
        r.get("status") == "cancelled" and r.get("execution_started") is True
        for r in records if r["specification"]["scenario"] == "running_cancel"
    )
    unexpected_exits = attempt_stats.get("unexpected_exits", 0)
    invariants = {
        "every_accepted_job_reached_a_terminal_state": accepted == config.jobs
        and sum(statuses.values()) == config.jobs,
        "terminal_states_match_the_declared_scenario": statuses == expected,
        "one_job_id_per_idempotency_key": unique_ids == config.jobs,
        "every_replay_returned_the_original_job": replay_count == config.jobs and replays_match,
        "different_payload_with_the_same_key_was_rejected": conflicts_rejected == 1,
        "preexisting_bytes_were_preserved": attempt_stats.get("collision_intact", True),
        "mcp_and_database_terminal_states_agree": states_match and len(database_states) == config.jobs,
        "artifacts_match_terminal_states": artifacts_valid,
        "published_provenance_matches_dataset_bytes": digests_valid,
        "running_cancellation_reached_execution": running_cancelled,
        "worker_recovery_was_exercised": restarts == (1 if config.restart_worker else 0)
        and recovered_jobs == (1 if config.restart_worker else 0),
        "no_client_or_worker_errors": not errors and unexpected_exits == 0,
    }
    public_jobs = []
    for record in records:
        database = database_states.get(record.get("job_id"), {})
        created_at = database.get("created_at")
        finished_at = database.get("finished_at")
        service_completion = (
            round((finished_at - created_at).total_seconds(), 6)
            if created_at is not None and finished_at is not None
            else None
        )
        public_jobs.append(
            {
                "job_id": record.get("job_id"),
                "operation": record["specification"]["operation"],
                "scenario": record["specification"]["scenario"],
                "client": record["client"],
                "expected_status": record["specification"]["expected"],
                "status": record.get("status"),
                "attempt": record.get("attempt"),
                "execution_started": record.get("execution_started"),
                "enqueue_seconds": record.get("enqueue_seconds"),
                "replay_seconds": record.get("replay_seconds"),
                "observed_terminal_seconds": record.get("observed_terminal_seconds"),
                "service_completion_seconds": service_completion,
            }
        )
    return {
        "schema_version": 1,
        "started_at": started_at,
        "duration_seconds": round(duration, 6),
        "configuration": {
            **asdict(config),
            "client_modes": [
                ["stable", "legacy", "modern"][index % 3]
                for index in range(config.clients)
            ],
            "workload": "controlled buffer_layer run_operation and one-step execute_plan with fault injection",
            "gate": {
                "deadline_seconds": config.timeout_seconds,
                "expected_terminal_states": expected,
                "performance_threshold": None,
            },
        },
        "passed": all(invariants.values()) and duration < config.timeout_seconds,
        "invariants": invariants,
        "jobs": {"accepted": accepted, **statuses},
        "job_results": public_jobs,
        "idempotency": {
            "replays": replay_count,
            "conflicts_rejected": conflicts_rejected,
            "collisions_preserved": collisions_preserved,
        },
        "workers": {
            "restarts": restarts,
            "recovered_jobs": recovered_jobs,
            **attempt_stats,
        },
        "throughput_terminal_jobs_per_second": round(sum(statuses.values()) / duration, 6)
        if duration > 0
        else 0,
        "latency_seconds": {
            "enqueue": _percentiles([r["enqueue_seconds"] for r in records if "enqueue_seconds" in r]),
            "replay": _percentiles([r["replay_seconds"] for r in records if "replay_seconds" in r]),
            "observed_terminal": _percentiles(
                [r["observed_terminal_seconds"] for r in records if "observed_terminal_seconds" in r]
            ),
            "service_completion": _percentiles(
                [job["service_completion_seconds"] for job in public_jobs if job["service_completion_seconds"] is not None]
            ),
        },
        "memory": {
            "measured": False,
            "reason": "No cross-platform process-tree RSS measurement is available in the standard library.",
        },
        "errors": errors,
    }


async def _exercise(
    database_url: str,
    workspace: Path,
    config: LoadConfig,
    env: dict[str, str],
    http_url: str | None,
    records: list[dict],
    counters: dict,
):
    source = workspace / "input.parquet"
    gpd.GeoDataFrame(
        {"name": ["origin"]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    ).to_parquet(source)
    specifications = _specifications(workspace, source, config.jobs, config.restart_worker)
    modes = ["stable", "legacy", "modern"]
    assignments = [[] for _ in range(config.clients)]
    for index, specification in enumerate(specifications):
        assignments[index % config.clients].append(specification)
    queued_cancel_done = anyio.Event()
    recovery_started = anyio.Event()
    all_terminal = anyio.Event()
    terminal = 0
    workers: dict[str, subprocess.Popen] = {}
    logical_worker_ids: dict[str, str] = {}
    log_directory = workspace / ".load-logs"
    log_directory.mkdir()

    def spawn(worker_id: str):
        logical_id = logical_worker_ids.get(worker_id, worker_id)
        worker_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"mapsmith-load-{logical_id}"))
        logical_worker_ids[worker_uuid] = logical_id
        workers[worker_uuid] = _spawn_worker(env, logical_id, log_directory)

    async def wait_for_marker(name: str):
        deadline = time.monotonic() + config.timeout_seconds
        while time.monotonic() < deadline:
            if any((workspace / ".mapsmith").rglob(name)):
                return True
            await anyio.sleep(0.05)
        raise TimeoutError(f"controlled execution marker {name} did not appear")

    async def client_work(client_index: int, assigned: list[dict]):
        nonlocal terminal
        mode = modes[client_index % len(modes)]
        if all(specification["index"] != 0 for specification in assigned):
            await queued_cancel_done.wait()
        async with _client(env, config.transport, mode, http_url) as client:
            pending = []
            for specification in assigned:
                submitted_at = time.monotonic()
                created = await _create(client, mode, specification)
                enqueue_seconds = time.monotonic() - submitted_at
                job_id = _created_id(created, mode)
                replay_started = time.monotonic()
                replay = await _create(client, mode, specification)
                replay_id = _created_id(replay, mode)
                record = {
                    "job_id": job_id,
                    "replay_ids": [replay_id],
                    "client": mode,
                    "specification": specification,
                    "enqueue_seconds": round(enqueue_seconds, 6),
                    "replay_seconds": round(time.monotonic() - replay_started, 6),
                    "submitted_at": submitted_at,
                }
                records.append(record)
                counters["replays"] += 1
                if specification["index"] == 1:
                    conflict = await _create(client, mode, specification, conflict=True)
                    if isinstance(conflict, CallToolResult) and conflict.is_error:
                        serialized = conflict.model_dump_json()
                        if "IDEMPOTENCY_KEY_REUSED" not in serialized:
                            raise AssertionError(serialized)
                        counters["conflicts"] += 1
                    else:
                        raise AssertionError("a conflicting idempotency payload was accepted")

                    collision_output = workspace / "preexisting.parquet"
                    collision_output.write_bytes(b"different preexisting bytes")
                    collision = {
                        "operation": "run_operation",
                        "key": f"collision-{uuid.uuid4().hex}",
                        "arguments": {
                            "input_path": str(source),
                            "distance_meters": 1,
                            "output_path": str(collision_output),
                        },
                    }
                    refused = await _create(client, mode, collision)
                    if not isinstance(refused, CallToolResult) or not refused.is_error:
                        raise AssertionError("a preexisting output was accepted")
                    if collision_output.read_bytes() != b"different preexisting bytes":
                        raise AssertionError("preexisting bytes were replaced")
                    counters["collisions"] += 1
                if specification["scenario"] == "queued_cancel":
                    await _cancel(client, mode, job_id)
                    queued_cancel_done.set()
                elif specification["scenario"] == "running_cancel":
                    record["execution_started"] = await wait_for_marker("hang.started")
                    await _cancel(client, mode, job_id)
                elif specification["scenario"] == "worker_recovery" and config.restart_worker:
                    record["execution_started"] = await wait_for_marker("pause.started")
                    recovery_started.set()
                pending.append(record)

            async def finish(record):
                nonlocal terminal
                view = await _poll(
                    client,
                    mode,
                    record["job_id"],
                    time.monotonic() + config.timeout_seconds,
                )
                record.update(
                    {
                        "status": view["status"],
                        "attempt": view["attempt"],
                        "observed_terminal_seconds": round(
                            time.monotonic() - record["submitted_at"], 6
                        ),
                    }
                )
                terminal += 1
                if terminal == config.jobs:
                    all_terminal.set()

            async with anyio.create_task_group() as polling:
                for record in pending:
                    polling.start_soon(finish, record)

    async def supervise_workers():
        await queued_cancel_done.wait()
        for index in range(config.workers):
            spawn(f"worker-{index}")
        while not all_terminal.is_set():
            if config.restart_worker and counters["restarts"] == 0 and recovery_started.is_set():
                recovery = next(
                    record for record in records
                    if record["specification"]["scenario"] == "worker_recovery"
                )
                import psycopg

                with psycopg.connect(database_url) as conn:
                    owner = str(
                        conn.execute(
                            "SELECT lease_owner FROM mapsmith_jobs WHERE id=%s",
                            (recovery["job_id"],),
                        ).fetchone()[0]
                    )
                _terminate(workers[owner])
                counters["restarts"] += 1
                spawn(owner)
                (workspace / "pause.release").write_text("release", encoding="utf-8")
            for worker_id, process in list(workers.items()):
                if process.poll() is not None:
                    counters["unexpected_exits"] += 1
                    spawn(worker_id)
            await anyio.sleep(0.02)
        await all_terminal.wait()

    try:
        async with anyio.create_task_group() as group:
            for index, assigned in enumerate(assignments):
                group.start_soon(client_work, index, assigned)
            group.start_soon(supervise_workers)
    finally:
        for process in workers.values():
            _terminate(process)


def run_load(*, database_url: str, workspace: Path, config: LoadConfig) -> dict:
    """Run the bounded scenario and return a JSON-serializable measured report."""
    workspace.mkdir(parents=True, exist_ok=True)
    migrate(database_url)
    env = _environment(database_url, workspace)
    records: list[dict] = []
    counters = {
        "replays": 0,
        "conflicts": 0,
        "collisions": 0,
        "restarts": 0,
        "unexpected_exits": 0,
    }
    errors: list[str] = []
    started_at = datetime.now(UTC).isoformat()
    started = time.monotonic()
    http_context = _http_server(env) if config.transport == "http" else None

    def exercise(http_url=None):
        async def bounded():
            with anyio.fail_after(config.timeout_seconds):
                await _exercise(
                    database_url, workspace, config, env, http_url, records, counters
                )

        anyio.run(bounded)

    try:
        if http_context is None:
            exercise()
        else:
            with http_context as http_url:
                exercise(http_url)
    except Exception as exc:
        errors.append(_redact(exc, database_url, workspace))
    duration = time.monotonic() - started
    try:
        database_states, attempt_stats = _database_state(database_url)
    except Exception as exc:
        database_states, attempt_stats = {}, {"publication_attempts": 0, "retry_attempts": 0}
        errors.append(_redact(exc, database_url, workspace))
    attempt_stats["unexpected_exits"] = counters["unexpected_exits"]
    collision_output = workspace / "preexisting.parquet"
    attempt_stats["collision_intact"] = (
        collision_output.is_file()
        and collision_output.read_bytes() == b"different preexisting bytes"
    )
    return _make_report(
        config,
        records,
        counters["replays"],
        counters["conflicts"],
        counters["collisions"],
        counters["restarts"],
        duration,
        started_at,
        database_states,
        attempt_stats,
        errors,
        workspace,
    )


def serialize_report(report: dict) -> str:
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


@contextmanager
def _isolated_database(base: str):
    import psycopg

    schema = f"durable_load_{uuid.uuid4().hex}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    separator = "&" if "?" in base else "?"
    url = f"{base}{separator}options={quote(f'-csearch_path={schema}', safe='')}"
    try:
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=12)
    parser.add_argument("--clients", type=int, default=3)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--no-restart", action="store_true")
    parser.add_argument("--report", type=Path, default=Path("durable-load-report.json"))
    arguments = parser.parse_args()
    database_url = os.environ.get("MAPSMITH_TEST_DATABASE_URL")
    if not database_url:
        parser.error("MAPSMITH_TEST_DATABASE_URL is required; production DATABASE_URL is not used")
    config = LoadConfig(
        jobs=arguments.jobs,
        clients=arguments.clients,
        workers=arguments.workers,
        transport=arguments.transport,
        timeout_seconds=arguments.timeout,
        restart_worker=not arguments.no_restart,
    )
    with _isolated_database(database_url) as isolated:
        with tempfile.TemporaryDirectory(prefix="mapsmith-durable-load-") as directory:
            report = run_load(database_url=isolated, workspace=Path(directory), config=config)
    arguments.report.write_text(serialize_report(report), encoding="utf-8")
    print(serialize_report(report), end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
