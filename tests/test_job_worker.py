"""Real subprocess supervision and crash recovery for durable workers."""

import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import geopandas as gpd
import pytest

psycopg = pytest.importorskip("psycopg")
from shapely.geometry import Point

from mapsmith.jobs.context import JobContext
from mapsmith.jobs.models import EnqueueRequest, JobState
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import enqueue, get, request_cancel
from mapsmith.jobs.store import claim
from mapsmith.jobs.worker import _service_ipc
from mapsmith.provenance import dataset_sha256


def _accepted(postgres_url, tmp_path, monkeypatch, name):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    source = tmp_path / "input.parquet"
    gpd.GeoDataFrame(
        {"name": ["origin"]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    ).to_parquet(source)
    output = tmp_path / name
    accepted = enqueue(
        EnqueueRequest(
            namespace="test",
            operation="buffer_layer",
            request={
                "input_path": str(source),
                "distance_meters": 10,
                "output_path": str(output),
            },
            idempotency_key=uuid.uuid4().hex,
            workspace=str(tmp_path),
            output_paths=[str(output)],
            created_with_version="0.16.0",
        )
    )
    return accepted, output


def _environment(tmp_path, postgres_url):
    root = Path(__file__).resolve().parents[1]
    fixtures = root / "tests" / "fixtures"
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir(exist_ok=True)
    (bootstrap / "sitecustomize.py").write_text(
        f"import sys;sys.path.insert(0, {str(fixtures)!r});"
        "import job_controlled_engine;job_controlled_engine.install()\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["DATABASE_URL"] = postgres_url
    env["MAPSMITH_WORKSPACE"] = str(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join((str(bootstrap), str(root / "src")))
    env["MAPSMITH_WORKER_NAMESPACE"] = "test"
    env["MAPSMITH_WORKER_HEARTBEAT_SECONDS"] = "0.1"
    env["MAPSMITH_WORKER_RETRY_DELAY_SECONDS"] = "0"
    return env


def _run_worker(tmp_path, postgres_url, *arguments, timeout=90):
    completed = subprocess.run(
        [sys.executable, "-m", "mapsmith.jobs.worker", *arguments],
        env=_environment(tmp_path, postgres_url),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed


def _wait_for(predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError("condition was not met before the test timeout")


def _calls(workspace):
    path = workspace / "calls.json"
    return json.loads(path.read_text())["count"] if path.exists() else 0


def _watch_path(path: Path, pid: int):
    code = """
import os,signal,subprocess,sys,time
from pathlib import Path
path=Path(sys.argv[1])
pid=int(sys.argv[2])
deadline=time.monotonic()+60
while time.monotonic()<deadline:
    if path.exists():
        if os.name=='nt':
            subprocess.run(['taskkill','/PID',str(pid),'/T','/F'],check=False)
        else:
            os.kill(pid,signal.SIGTERM)
        break
    time.sleep(0.01)
"""
    return subprocess.Popen([sys.executable, "-c", code, str(path), str(pid)])


def _watch_commit(job_id, pid: int, postgres_url):
    code = """
import os,signal,subprocess,sys,time
import psycopg
job_id=sys.argv[1]
pid=int(sys.argv[2])
deadline=time.monotonic()+60
while time.monotonic()<deadline:
    with psycopg.connect(os.environ['DATABASE_URL']) as conn:
        row=conn.execute('SELECT status FROM mapsmith_jobs WHERE id=%s::uuid',(job_id,)).fetchone()
    if row and row[0]=='succeeded':
        if os.name=='nt':
            subprocess.run(['taskkill','/PID',str(pid),'/T','/F'],check=False)
        else:
            os.kill(pid,signal.SIGTERM)
        break
    time.sleep(0.01)
"""
    env = os.environ.copy()
    env["DATABASE_URL"] = postgres_url
    return subprocess.Popen([sys.executable, "-c", code, str(job_id), str(pid)], env=env)


def _lease_expired(postgres_url, job_id) -> bool:
    with psycopg.connect(postgres_url) as conn:
        return conn.execute(
            "SELECT lease_expires_at <= now() FROM mapsmith_jobs WHERE id=%s", (job_id,)
        ).fetchone()[0]


def test_worker_executes_a_real_spawned_attempt(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "success.parquet")

    _run_worker(tmp_path, postgres_url, "--once")

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.SUCCEEDED
    assert finished.result["ran"] is True
    assert finished.result["output"] == str(output)
    assert output.is_file()
    assert _calls(tmp_path) == 1


def test_checkpoint_retries_a_transient_response_permission_error(postgres_url, tmp_path, monkeypatch):
    accepted, _ = _accepted(postgres_url, tmp_path, monkeypatch, "ipc.parquet")
    claimed = claim(uuid.uuid4(), 60, namespace="test")
    assert claimed is not None and claimed.job_id == accepted.job_id
    ipc = tmp_path / "ipc"
    context = JobContext(claimed, ipc_dir=str(ipc))
    real_read_text = Path.read_text
    response_blocked = True

    def block_first_response_read(path, *args, **kwargs):
        nonlocal response_blocked
        if path.suffix == ".response" and response_blocked:
            response_blocked = False
            raise PermissionError(13, "Permission denied", str(path))
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", block_first_response_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(context.checkpoint)
        _wait_for(lambda: ipc.is_dir() and any(ipc.glob("*.request")), timeout=5)
        assert _service_ipc(claimed, ipc) == "running"
        assert pending.result(timeout=5) is None

    assert response_blocked is False
    assert not list(ipc.iterdir())


def test_attempt_disables_inherited_proj_network(postgres_url, tmp_path, monkeypatch):
    accepted, _ = _accepted(postgres_url, tmp_path, monkeypatch, "success.parquet")
    monkeypatch.setenv("PROJ_NETWORK", "ON")

    _run_worker(tmp_path, postgres_url, "--once")

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.SUCCEEDED
    assert finished.result["engine_used"] == "proj_network=False"


@pytest.mark.parametrize("name", ["crash.parquet", "crash-after-output.parquet"])
def test_child_crash_retries_then_succeeds(postgres_url, tmp_path, monkeypatch, name):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, name)

    _run_worker(tmp_path, postgres_url, "--once")
    assert get("test", accepted.job_id).status is JobState.RETRY_WAIT
    _run_worker(tmp_path, postgres_url, "--once")

    assert get("test", accepted.job_id).status is JobState.SUCCEEDED
    assert output.is_file()
    assert _calls(tmp_path) == 2


def test_crash_after_seal_never_reruns_the_engine(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "seal-crash.parquet")

    _run_worker(tmp_path, postgres_url, "--once")

    assert get("test", accepted.job_id).status is JobState.SUCCEEDED
    assert output.is_file()
    assert _calls(tmp_path) == 1


def test_parent_crash_during_link_recovers_without_rerun(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    source = tmp_path / "input.parquet"
    gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:4326").to_parquet(source)
    outputs = [tmp_path / f"item-{index:02d}.parquet" for index in range(20)]
    plan = {
        "goal": "parent crash during a multi-artifact publication",
        "steps": [
            {
                "id": f"step_{index:02d}",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(source),
                    "distance_meters": 10,
                    "output_path": str(output),
                },
            }
            for index, output in enumerate(outputs)
        ],
    }
    accepted = enqueue(
        EnqueueRequest(
            namespace="test",
            operation="execute_plan",
            request={"plan": plan},
            idempotency_key=uuid.uuid4().hex,
            workspace=str(tmp_path),
            output_paths=[str(output) for output in outputs],
            created_with_version="0.16.0",
        )
    )
    monkeypatch.setenv("MAPSMITH_WORKER_LEASE_SECONDS", "0.2")
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=_environment(tmp_path, postgres_url),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    watcher = _watch_path(outputs[0], process.pid)
    try:
        returncode = process.wait(timeout=90)
        interrupted = get("test", accepted.job_id)
        assert returncode != 0, f"{returncode}: {interrupted.status} {interrupted.error} {interrupted.result}"
        assert watcher.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
    interrupted = get("test", accepted.job_id)
    assert interrupted.status is JobState.RUNNING, f"{interrupted.error}: {interrupted.result}"
    _wait_for(lambda: _lease_expired(postgres_url, accepted.job_id))
    _run_worker(tmp_path, postgres_url, "--once")

    recovered = get("test", accepted.job_id)
    assert recovered.status is JobState.SUCCEEDED, f"{recovered.error}: {recovered.result}"
    assert all(output.is_file() for output in outputs)
    assert _calls(tmp_path) == 20


def test_commit_survives_a_parent_crash_before_the_response(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "after-commit.parquet")
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.worker"],
        env=_environment(tmp_path, postgres_url),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    watcher = _watch_commit(accepted.job_id, process.pid, postgres_url)
    try:
        assert process.wait(timeout=60) != 0
        assert watcher.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)

    assert get("test", accepted.job_id).status is JobState.SUCCEEDED
    assert output.is_file()
    assert _calls(tmp_path) == 1


def test_cancel_terminates_a_hung_native_attempt(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "hang.parquet")
    env = _environment(tmp_path, postgres_url)
    env["MAPSMITH_WORKER_CANCEL_GRACE_SECONDS"] = "0.2"
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(
            lambda: any((tmp_path / ".mapsmith").rglob("hang.started"))
        )
        request_cancel("test", accepted.job_id)
        process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.CANCELLED
    assert not output.exists()
    assert _calls(tmp_path) == 1


def test_native_timeout_is_a_retryable_crash(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "hang.parquet")
    env = _environment(tmp_path, postgres_url)
    env["MAPSMITH_WORKER_EXECUTION_TIMEOUT_SECONDS"] = "0.2"
    completed = subprocess.run(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert get("test", accepted.job_id).status is JobState.RETRY_WAIT
    assert not output.exists()


def test_direct_child_exit_does_not_leave_a_writing_descendant(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "orphan.parquet")
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("UPDATE mapsmith_jobs SET max_attempts=1 WHERE id=%s", (accepted.job_id,))

    _run_worker(tmp_path, postgres_url, "--once")
    assert get("test", accepted.job_id).status is JobState.FAILED
    time.sleep(0.8)
    assert not output.with_suffix(".escaped").exists()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("domain-error", JobState.FAILED),
        ("write-then-fail", JobState.FAILED),
        ("error-with-path", JobState.FAILED),
        ("cooperative-cancel", JobState.CANCELLED),
    ],
)
def test_failed_or_cancelled_plan_publishes_only_sealed_partial_work(
    postgres_url, tmp_path, monkeypatch, mode, expected
):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    source = tmp_path / "input.parquet"
    gpd.GeoDataFrame(
        {"name": ["origin"]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    ).to_parquet(source)
    first = tmp_path / "first.parquet"
    second = tmp_path / f"{mode}.parquet"
    plan = {
        "goal": "partial durable plan",
        "steps": [
            {
                "id": "first",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(source),
                    "distance_meters": 10,
                    "output_path": str(first),
                },
            },
            {
                "id": "second",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(first),
                    "distance_meters": 10,
                    "output_path": str(second),
                },
            },
        ],
    }
    accepted = enqueue(
        EnqueueRequest(
            namespace="test",
            operation="execute_plan",
            request={"plan": plan},
            idempotency_key=uuid.uuid4().hex,
            workspace=str(tmp_path),
            output_paths=[str(first), str(second)],
            created_with_version="0.16.0",
        )
    )

    _run_worker(tmp_path, postgres_url, "--once")

    finished = get("test", accepted.job_id)
    assert finished.status is expected
    assert first.is_file()
    assert not second.exists()
    assert finished.result["executed"] is False
    assert finished.result["plan_manifest"] == str(first) + ".plan.json"
    assert Path(finished.result["plan_manifest"]).is_file()
    assert ".mapsmith" not in json.dumps(finished.result)
    assert _calls(tmp_path) == 2


def _accepted_partial_plan(postgres_url, tmp_path, monkeypatch, mode):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    source = tmp_path / "input.parquet"
    gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:4326").to_parquet(source)
    first = tmp_path / "first.parquet"
    second = tmp_path / f"{mode}.parquet"
    plan = {
        "goal": "partial durable plan",
        "steps": [
            {
                "id": "first",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(source),
                    "distance_meters": 10,
                    "output_path": str(first),
                },
            },
            {
                "id": "second",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(first),
                    "distance_meters": 10,
                    "output_path": str(second),
                },
            },
        ],
    }
    accepted = enqueue(
        EnqueueRequest(
            namespace="test",
            operation="execute_plan",
            request={"plan": plan},
            idempotency_key=uuid.uuid4().hex,
            workspace=str(tmp_path),
            output_paths=[str(first), str(second)],
            created_with_version="0.16.0",
        )
    )
    return accepted, first, second


def test_forced_cancellation_publishes_completed_steps(postgres_url, tmp_path, monkeypatch):
    accepted, first, second = _accepted_partial_plan(
        postgres_url, tmp_path, monkeypatch, "hang"
    )
    env = _environment(tmp_path, postgres_url)
    env["MAPSMITH_WORKER_CANCEL_GRACE_SECONDS"] = "0.2"
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(lambda: any((tmp_path / ".mapsmith").rglob("hang.started")))
        request_cancel("test", accepted.job_id)
        process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.CANCELLED
    assert first.is_file()
    assert not second.exists()
    assert Path(str(first) + ".plan.json").is_file()


def test_retry_exhaustion_publishes_completed_steps(postgres_url, tmp_path, monkeypatch):
    accepted, first, second = _accepted_partial_plan(
        postgres_url, tmp_path, monkeypatch, "always-crash"
    )
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("UPDATE mapsmith_jobs SET max_attempts=1 WHERE id=%s", (accepted.job_id,))

    _run_worker(tmp_path, postgres_url, "--once")

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.FAILED
    assert first.is_file()
    assert not second.exists()
    assert Path(str(first) + ".plan.json").is_file()


def test_same_basename_plan_outputs_keep_distinct_bytes_and_manifests(
    postgres_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    source = tmp_path / "input.parquet"
    gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:4326").to_parquet(source)
    first = tmp_path / "a" / "same.parquet"
    second = tmp_path / "b" / "same.parquet"
    plan = {
        "goal": "same basenames in different directories",
        "steps": [
            {
                "id": "first",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(source),
                    "distance_meters": 10,
                    "output_path": str(first),
                },
            },
            {
                "id": "second",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": "$first",
                    "distance_meters": 20,
                    "output_path": str(second),
                },
            },
        ],
    }
    accepted = enqueue(
        EnqueueRequest(
            namespace="test",
            operation="execute_plan",
            request={"plan": plan},
            idempotency_key=uuid.uuid4().hex,
            workspace=str(tmp_path),
            output_paths=[str(first), str(second)],
            created_with_version="0.16.0",
        )
    )
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "DATABASE_URL": postgres_url,
            "MAPSMITH_WORKSPACE": str(tmp_path),
            "MAPSMITH_WORKER_NAMESPACE": "test",
            "MAPSMITH_WORKER_RETRY_DELAY_SECONDS": "0",
        }
    )
    completed = subprocess.run(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.SUCCEEDED, json.dumps(finished.result) + str(finished.error)
    assert first.is_file() and second.is_file()
    assert dataset_sha256(first) != dataset_sha256(second)
    for path, step_id in ((first, "first"), (second, "second")):
        manifest = json.loads(Path(str(path) + ".provenance.json").read_text(encoding="utf-8"))
        assert manifest["output"]["sha256"] == dataset_sha256(path)
        step = next(step for step in finished.result["steps"] if step["id"] == step_id)
        assert step["output"] == str(path)


def test_two_workers_execute_only_one_attempt(postgres_url, tmp_path, monkeypatch):
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "success.parquet")
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
            env=_environment(tmp_path, postgres_url),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    for process in processes:
        assert process.wait(timeout=60) == 0

    finished = get("test", accepted.job_id)
    assert finished.status is JobState.SUCCEEDED, f"{finished.error}: {finished.result}"
    assert output.is_file()
    assert _calls(tmp_path) == 1
