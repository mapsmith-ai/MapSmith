"""Durable execution at the service boundary and through real MCP clients."""

import json
import os
import socket
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import anyio
import geopandas as gpd
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from shapely.geometry import Point

from mapsmith import server
from mapsmith.jobs.models import JobError, JobState, TerminalOutcome
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.store import claim, finish

ROOT = Path(__file__).resolve().parent.parent


def _input(workspace):
    source = workspace / "input.parquet"
    gpd.GeoDataFrame(
        {"name": ["origin"]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    ).to_parquet(source)
    return source


def _arguments(workspace, name="out.parquet"):
    return {
        "input_path": str(_input(workspace)),
        "distance_meters": 10,
        "output_path": str(workspace / name),
    }


def _durable(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.setenv("MAPSMITH_DURABLE_JOBS", "1")
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    migrate(postgres_url)
    return _input(tmp_path)


def test_sync_rejects_an_idempotency_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MAPSMITH_DURABLE_JOBS", raising=False)
    with pytest.raises(JobError) as refused:
        server.run_operation(
            "buffer_layer",
            _arguments(tmp_path),
            execution_mode="sync",
            idempotency_key="not-valid-for-sync",
        )
    assert refused.value.code == "IDEMPOTENCY_KEY_SYNC"


def test_async_requires_database(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("MAPSMITH_DURABLE_JOBS", "1")
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    with pytest.raises(JobError) as refused:
        server.run_operation("buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="a")
    assert refused.value.code == "ASYNC_REQUIRES_DATABASE"


def test_async_requires_explicit_durable_mode(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.delenv("MAPSMITH_DURABLE_JOBS", raising=False)
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    with pytest.raises(JobError) as refused:
        server.run_operation("buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="a")
    assert refused.value.code == "DURABLE_JOBS_DISABLED"


def test_enqueue_replay_get_and_cancel(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    arguments = _arguments(tmp_path)

    accepted = server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="same-key"
    )
    replay = server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="same-key"
    )
    assert accepted["job_id"] == replay["job_id"]
    assert accepted["status"] == "queued"
    assert server.manage_job("get", accepted["job_id"])["status"] == "queued"
    cancelled = server.manage_job("cancel", accepted["job_id"])
    assert cancelled["status"] == "cancelled"
    assert server.manage_job("get", accepted["job_id"])["status"] == "cancelled"
    assert not Path(arguments["output_path"]).exists()


def test_failed_job_is_a_normal_terminal_view(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    accepted = server.run_operation(
        "buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="failure"
    )
    claimed = claim(uuid.uuid4(), 60)
    assert claimed is not None
    finish(
        claimed,
        TerminalOutcome(
            JobState.FAILED,
            result={"executed": False, "reason": "known failure"},
            error="known failure",
        ),
    )

    view = server.manage_job("get", accepted["job_id"])
    assert view["status"] == "failed"
    assert view["result"]["executed"] is False
    assert view["error"] == "known failure"


def test_sync_writer_cannot_bypass_an_async_reservation(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    arguments = _arguments(tmp_path)
    server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="reserved"
    )

    with pytest.raises(JobError) as refused:
        server.run_operation("buffer_layer", arguments)
    assert refused.value.code == "OUTPUT_RESERVED"
    assert not Path(arguments["output_path"]).exists()


def _payload(result):
    payload = result.structured_content
    if payload is None:
        return json.loads("".join(item.text for item in result.content if hasattr(item, "text")))
    if set(payload) == {"result"}:
        return payload["result"]
    return payload


def _environment(postgres_url, workspace):
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
            "DATABASE_URL": postgres_url,
            "MAPSMITH_DURABLE_JOBS": "1",
            "MAPSMITH_WORKSPACE": str(workspace),
            "MAPSMITH_WORKER_RETRY_DELAY_SECONDS": "0",
        }
    )
    return env


def _worker_once(postgres_url, workspace):
    completed = subprocess.run(
        [sys.executable, "-m", "mapsmith.jobs.worker", "--once"],
        env=_environment(postgres_url, workspace),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@contextmanager
def _http_server(postgres_url, workspace, env_updates=None):
    port = socket.socket()
    with port:
        port.bind(("127.0.0.1", 0))
        number = port.getsockname()[1]
    env = _environment(postgres_url, workspace)
    env.update(env_updates or {})
    env.update({"MAPSMITH_TRANSPORT": "http", "MAPSMITH_HOST": "127.0.0.1", "MAPSMITH_PORT": str(number)})
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.server"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import time

        deadline = time.monotonic() + 30
        while True:
            try:
                with socket.create_connection(("127.0.0.1", number), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("HTTP server did not become ready")
                time.sleep(0.05)
        yield number
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)


def _run(coro):
    async def bounded():
        with anyio.fail_after(120):
            return await coro

    return anyio.run(bounded)


@pytest.mark.parametrize("transport,mode", [("stdio", "legacy"), ("stdio", "2026-07-28"), ("http", "2026-07-28")])
def test_real_clients_run_both_async_entry_points(postgres_url, tmp_path, monkeypatch, transport, mode):
    _durable(postgres_url, tmp_path, monkeypatch)

    async def exercise(client):
        assert len((await client.list_tools()).tools) == 31
        operation = await client.call_tool(
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path, "operation.parquet"),
                "execution_mode": "async",
                "idempotency_key": "operation",
            },
        )
        assert operation.is_error is False
        operation_id = _payload(operation)["job_id"]
        _worker_once(postgres_url, tmp_path)
        operation_view = _payload(await client.call_tool("manage_job", {"action": "get", "job_id": operation_id}))
        assert operation_view["status"] == "succeeded"
        assert operation_view["result"]["ran"] is True

        plan = {
            "goal": "durable client plan",
            "steps": [
                {
                    "id": "buffered",
                    "operation": "buffer_layer",
                    "arguments": _arguments(tmp_path, "plan.parquet"),
                }
            ],
        }
        planned = await client.call_tool(
            "execute_plan",
            {"plan": plan, "execution_mode": "async", "idempotency_key": "plan"},
        )
        assert planned.is_error is False
        plan_id = _payload(planned)["job_id"]
        _worker_once(postgres_url, tmp_path)
        plan_view = _payload(await client.call_tool("manage_job", {"action": "get", "job_id": plan_id}))
        assert plan_view["status"] == "succeeded", json.dumps(plan_view)
        assert plan_view["result"]["executed"] is True

        missing = await client.call_tool("manage_job", {"action": "get", "job_id": str(uuid.uuid4())})
        assert missing.is_error is True
        serialized = missing.model_dump_json()
        assert "JOB_NOT_FOUND" in serialized
        assert postgres_url not in serialized

    if transport == "stdio":
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mapsmith.server"],
            env=_environment(postgres_url, tmp_path),
            cwd=ROOT,
        )

        async def stdio_exercise():
            async with Client(parameters, mode=mode, read_timeout_seconds=60) as client:
                await exercise(client)

        _run(stdio_exercise())
    else:
        with _http_server(postgres_url, tmp_path) as port:
            async def http_exercise():
                async with Client(f"http://127.0.0.1:{port}/mcp", mode=mode, read_timeout_seconds=60) as client:
                    await exercise(client)

            _run(http_exercise())
