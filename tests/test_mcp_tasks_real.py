"""SEP-2663 interoperability through real MCP stdio and HTTP clients."""

import json
import sys
import uuid
from pathlib import Path

import anyio
import pytest
from mcp.client import Client
from mcp.client.extension import ClientExtension, ResultClaim
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError
from mcp.types import CLIENT_CAPABILITIES_META_KEY, PROTOCOL_VERSION_META_KEY, CallToolResult

from mapsmith.jobs.models import JobState, TerminalOutcome
from mapsmith.jobs.service import get as get_job
from mapsmith.jobs.service import require_durable_config
from mapsmith.jobs.store import claim, finish
from mapsmith.mcp_tasks import (
    CANCEL_TASK,
    GET_TASK,
    TASKS_EXTENSION,
    UPDATE_TASK,
    CreateStableTaskResult,
    TaskIdParams,
    UpdateTaskParams,
)
from test_durable_mcp import _arguments, _durable, _environment, _http_server, _run, _worker_once

ROOT = Path(__file__).resolve().parent.parent


async def _not_resolved(task, context):
    raise AssertionError("the test drives polling explicitly")


class _TasksClient(ClientExtension):
    identifier = TASKS_EXTENSION

    def claims(self):
        return [ResultClaim(result_type="task", model=CreateStableTaskResult, resolve=_not_resolved)]


def _client(target, *, capable=True):
    extensions = [_TasksClient()] if capable else []
    if isinstance(target, StdioServerParameters):
        return Client(target, mode="2026-07-28", read_timeout_seconds=60, extensions=extensions)
    return Client(target, mode="2026-07-28", read_timeout_seconds=60, extensions=extensions)


def _exercise_transport(transport, postgres_url, workspace, exercise, *, capable=True, database=True, durable=True):
    env_updates = {}
    if not database:
        env_updates["DATABASE_URL"] = ""
    if not durable:
        env_updates["MAPSMITH_DURABLE_JOBS"] = "0"
    if transport == "stdio":
        env = _environment(postgres_url, workspace)
        env.update(env_updates)
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mapsmith.server"],
            env=env,
            cwd=ROOT,
        )

        async def stdio_exercise():
            async with _client(parameters, capable=capable) as client:
                await exercise(client)

        _run(stdio_exercise())
    else:
        with _http_server(postgres_url, workspace, env_updates=env_updates) as port:
            async def http_exercise():
                async with _client(f"http://127.0.0.1:{port}/mcp", capable=capable) as client:
                    await exercise(client)

            _run(http_exercise())


async def _create(client, name, arguments):
    return await client.session.call_tool(name, arguments, allow_claimed=True)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_real_task_create_poll_result_and_replay(transport, postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    async def exercise(client):
        discovered = await client.session.send_discover("2026-07-28")
        assert TASKS_EXTENSION in discovered["capabilities"].get("extensions", {}), json.dumps(discovered)
        created = await _create(
            client,
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path, "operation.parquet"),
                "execution_mode": "async",
                "idempotency_key": "stable-operation",
            },
        )
        assert isinstance(created, CreateStableTaskResult)
        assert created.result_type == "task"
        assert created.status == "working"
        assert created.ttl_ms is None
        assert created.poll_interval_ms == 1000

        before = await client.request(GET_TASK, TaskIdParams(taskId=created.task_id))
        assert before.status == "working"
        assert before.result is None

        _worker_once(postgres_url, tmp_path)
        after = await client.request(GET_TASK, TaskIdParams(taskId=created.task_id))
        assert after.status == "completed"
        assert after.result["isError"] is False
        assert after.result["structuredContent"]["ran"] is True
        assert json.loads(after.result["content"][0]["text"])["ran"] is True

        from mcp.server.mcpserver.tools import Tool

        from mapsmith import server

        view = get_job(require_durable_config(tmp_path), created.task_id)
        expected = Tool.from_function(server.run_operation).fn_metadata.convert_result(view.result)
        assert after.result == expected.model_dump(by_alias=True, mode="json", exclude_none=True)

        replay = await _create(
            client,
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path, "operation.parquet"),
                "execution_mode": "async",
                "idempotency_key": "stable-operation",
            },
        )
        assert replay.task_id == created.task_id
        assert replay.status == "completed"

        plan = {
            "goal": "stable task plan",
            "steps": [{"id": "buffered", "operation": "buffer_layer", "arguments": _arguments(tmp_path, "plan.parquet")}],
        }
        planned = await _create(
            client,
            "execute_plan",
            {"plan": plan, "execution_mode": "async", "idempotency_key": "stable-plan"},
        )
        _worker_once(postgres_url, tmp_path)
        plan_result = await client.request(GET_TASK, TaskIdParams(taskId=planned.task_id))
        assert plan_result.status == "completed"
        assert plan_result.result["structuredContent"]["executed"] is True

    _exercise_transport(transport, postgres_url, tmp_path, exercise)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_real_task_update_cancel_and_unknown_id(transport, postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    async def exercise(client):
        created = await _create(
            client,
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path),
                "execution_mode": "async",
                "idempotency_key": "stable-cancel",
            },
        )
        updated = await client.request(
            UPDATE_TASK,
            UpdateTaskParams(taskId=created.task_id, inputResponses={"unused": {"action": "accept"}}),
        )
        assert updated.result_type == "complete"
        cancelled = await client.request(CANCEL_TASK, TaskIdParams(taskId=created.task_id))
        assert cancelled.result_type == "complete"
        view = await client.request(GET_TASK, TaskIdParams(taskId=created.task_id))
        assert view.status == "cancelled"
        assert not (tmp_path / "out.parquet").exists()

        with pytest.raises(MCPError) as missing:
            await client.request(GET_TASK, TaskIdParams(taskId=str(uuid.uuid4())))
        assert missing.value.code == -32602

    _exercise_transport(transport, postgres_url, tmp_path, exercise)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_non_declaring_real_clients_keep_the_normal_async_contract(transport, postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    async def exercise(client):
        result = await client.call_tool(
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path),
                "execution_mode": "async",
                "idempotency_key": "ordinary-async",
            },
        )
        assert result.is_error is False
        assert result.structured_content["status"] == "queued"
        view = await client.call_tool(
            "manage_job", {"action": "get", "job_id": result.structured_content["job_id"]}
        )
        assert view.structured_content["status"] == "queued"

    _exercise_transport(transport, postgres_url, tmp_path, exercise, capable=False)


def test_invalid_async_plan_returns_an_ordinary_result_without_a_task(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    async def exercise(client):
        result = await _create(
            client,
            "execute_plan",
            {
                "plan": {"goal": "invalid", "steps": []},
                "execution_mode": "async",
                "idempotency_key": "invalid-plan",
            },
        )
        assert isinstance(result, CallToolResult)
        assert result.is_error is True
        assert "job_id" not in result.model_dump_json()

    _exercise_transport("stdio", postgres_url, tmp_path, exercise)


async def _raw_call(process, request):
    await process.stdin.send((json.dumps(request) + "\n").encode())
    response = bytearray()
    with anyio.fail_after(20):
        while not response.endswith(b"\n"):
            response.extend(await process.stdout.receive())
    return json.loads(response)


def test_capability_does_not_leak_into_the_next_request(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    def request(request_id, output, key, *, capable):
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": "run_operation",
                "arguments": {
                    "operation": "buffer_layer",
                    "arguments": _arguments(tmp_path, output),
                    "execution_mode": "async",
                    "idempotency_key": key,
                },
                "_meta": {
                    PROTOCOL_VERSION_META_KEY: "2026-07-28",
                    CLIENT_CAPABILITIES_META_KEY: {
                        "extensions": {TASKS_EXTENSION: {}} if capable else {}
                    },
                },
            },
        }

    async def exercise():
        process = await anyio.open_process(
            [sys.executable, "-m", "mapsmith.server"],
            env=_environment(postgres_url, tmp_path),
            cwd=ROOT,
        )
        try:
            first = await _raw_call(
                process,
                request(1, "first.parquet", "capable-first", capable=True),
            )
            assert first["result"]["resultType"] == "task"
            assert first["result"]["status"] == "working"

            second = await _raw_call(
                process,
                request(2, "second.parquet", "not-capable-second", capable=False),
            )
            assert second["result"]["resultType"] == "complete"
            assert second["result"]["structuredContent"]["status"] == "queued"
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            await process.aclose()

    _run(exercise())


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_real_failed_task_omits_private_request_and_diagnostics(transport, postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    async def exercise(client):
        created = await _create(
            client,
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path),
                "execution_mode": "async",
                "idempotency_key": "private-sentinel-check",
            },
        )
        claimed = claim(uuid.uuid4(), 60)
        assert claimed is not None
        import psycopg

        with psycopg.connect(postgres_url) as conn:
            conn.execute(
                "UPDATE mapsmith_jobs SET request=jsonb_set(request, '{private_marker}', to_jsonb(%s::text), true) WHERE id=%s",
                ("private-request-sentinel", claimed.job_id),
            )
        finish(
            claimed,
            TerminalOutcome(
                JobState.FAILED,
                result={"ran": False, "operation": "buffer_layer"},
                error="safe public failure",
                diagnostics="private-diagnostics-sentinel",
            ),
        )

        view = await client.request(GET_TASK, TaskIdParams(taskId=created.task_id))
        serialized = json.dumps(view.model_dump(by_alias=True, mode="json"))
        assert view.status == "completed"
        assert view.result["isError"] is True
        assert "safe public failure" in serialized
        assert "private-request-sentinel" not in serialized
        assert "private-diagnostics-sentinel" not in serialized
        assert postgres_url not in serialized

    _exercise_transport(transport, postgres_url, tmp_path, exercise)


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize(("database", "durable"), [(False, True), (True, False)])
def test_invalid_durable_configuration_never_creates_a_task(
    transport, database, durable, postgres_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))

    async def exercise(client):
        result = await _create(
            client,
            "run_operation",
            {
                "operation": "buffer_layer",
                "arguments": _arguments(tmp_path),
                "execution_mode": "async",
                "idempotency_key": "invalid-configuration",
            },
        )
        assert isinstance(result, CallToolResult)
        assert result.is_error is True
        assert "taskId" not in result.model_dump_json()
        assert "job_id" not in result.model_dump_json()

    _exercise_transport(
        transport,
        postgres_url,
        tmp_path,
        exercise,
        database=database,
        durable=durable,
    )


def test_legacy_initialize_does_not_advertise_stable_tasks(tmp_path):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mapsmith.server"],
        env=_environment("", tmp_path),
        cwd=ROOT,
    )

    async def exercise():
        async with Client(parameters, mode="legacy", read_timeout_seconds=30) as client:
            initialized = client.session.initialize_result
            assert initialized is not None
            extensions = initialized.capabilities.extensions or {}
            assert TASKS_EXTENSION not in extensions

    _run(exercise())
