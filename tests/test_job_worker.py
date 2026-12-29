"""Real subprocess supervision and crash recovery for durable workers."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import geopandas as gpd
import psycopg
import pytest
from shapely.geometry import Point

from mapsmith.jobs.models import EnqueueRequest, JobState
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import enqueue, get, request_cancel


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
            subprocess.run(['taskkill','/PID',str(pid),'/F'],check=False)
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
            subprocess.run(['taskkill','/PID',str(pid),'/F'],check=False)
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
    accepted, output = _accepted(postgres_url, tmp_path, monkeypatch, "parent-crash.parquet")
    monkeypatch.setenv("MAPSMITH_WORKER_LEASE_SECONDS", "0.2")
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=_environment(tmp_path, postgres_url),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    watcher = _watch_path(output, process.pid)
    try:
        assert process.wait(timeout=60) != 0
        assert watcher.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
    _wait_for(lambda: _lease_expired(postgres_url, accepted.job_id))
    _run_worker(tmp_path, postgres_url, "--once")

    assert get("test", accepted.job_id).status is JobState.SUCCEEDED
    assert output.is_file()
    assert _calls(tmp_path) == 1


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
            lambda: any((tmp_path / ".mapsmith").glob("jobs/*/attempts/*/hang.started"))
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


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("domain-error", JobState.FAILED), ("cooperative-cancel", JobState.CANCELLED)],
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
    assert _calls(tmp_path) == 2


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

    assert get("test", accepted.job_id).status is JobState.SUCCEEDED
    assert output.is_file()
    assert _calls(tmp_path) == 1
