"""Real-process interoperability across MCP transports and protocol eras."""

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import anyio
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError

from mapsmith import __version__, ui

ROOT = Path(__file__).resolve().parent.parent
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "transport-test", "version": "0"},
    },
}


def _run(coro):
    async def bounded():
        with anyio.fail_after(60):
            return await coro

    return anyio.run(bounded)


def _stdio_parameters(script=None):
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mapsmith.server"] if script is None else [str(script)],
        env={"PYTHONPATH": str(ROOT / "src")},
        cwd=ROOT,
    )


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def _http_server():
    port = _free_port()
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
            "MAPSMITH_TRANSPORT": "http",
            "MAPSMITH_HOST": "127.0.0.1",
            "MAPSMITH_PORT": str(port),
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "mapsmith.server"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            if process.poll() is not None:
                raise RuntimeError(f"HTTP server exited with {process.returncode}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("HTTP server did not become ready")
                time.sleep(0.05)
        yield port
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        process.communicate(timeout=10)


async def _exercise_server(client, mode):
    assert client.protocol_version == ("2025-11-25" if mode == "legacy" else "2026-07-28")
    if mode == "legacy":
        initialized = client.session.initialize_result
        assert initialized is not None
        assert initialized.server_info.name == "mapsmith"
        assert initialized.server_info.version == __version__
        assert client.session.discover_result is None
    else:
        assert client.session.initialize_result is None
        if mode == "auto":
            assert client.session.discover_result is not None

    listed = await client.list_tools()
    assert len(listed.tools) == 30
    result = await client.call_tool("server_info", {})
    assert result.is_error is False
    payload = result.structured_content
    assert payload is not None
    if set(payload) == {"result"}:
        payload = payload["result"]
    assert payload["name"] == "mapsmith"
    assert payload["version"] == __version__

    panel = await client.read_resource(ui.MAP_UI_URI)
    assert len(panel.contents) == 1
    assert "ui/initialize" in panel.contents[0].text
    assert "ui/notifications/tool-result" in panel.contents[0].text


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_stdio_protocol_eras(mode):
    async def exercise():
        async with Client(_stdio_parameters(), mode=mode, read_timeout_seconds=30) as client:
            await _exercise_server(client, mode)

    _run(exercise())


@pytest.mark.parametrize("mode", ["legacy", "auto", "2026-07-28"])
def test_http_protocol_eras(mode):
    with _http_server() as port:
        async def exercise():
            url = f"http://127.0.0.1:{port}/mcp"
            async with Client(url, mode=mode, read_timeout_seconds=30) as client:
                await _exercise_server(client, mode)

        _run(exercise())


@pytest.mark.parametrize(
    ("tool", "sentinel", "trusted"),
    [
        ("domain_failure", "C:/not-a-real-place/domain-sentinel", True),
        ("library_failure", "C:/not-a-real-place/library-sentinel", False),
        ("internal_failure", "C:/not-a-real-place/internal-sentinel", False),
    ],
)
def test_real_client_error_visibility(tool, sentinel, trusted):
    async def exercise():
        script = ROOT / "tests" / "fixtures" / "mcp_error_server.py"
        async with Client(_stdio_parameters(script), mode="legacy", read_timeout_seconds=30) as client:
            try:
                result = await client.call_tool(tool, {})
            except MCPError as exc:
                assert sentinel not in str(exc)
                raise AssertionError("tool failure became a protocol error") from exc
            assert result.is_error is True
            text = "".join(getattr(item, "text", "") for item in result.content)
            serialized = result.model_dump_json(by_alias=True)
            if trusted:
                assert sentinel in text
                assert sentinel in serialized
            else:
                assert "Error executing tool" in text
                assert sentinel not in text
                assert sentinel not in serialized

    _run(exercise())


@pytest.mark.parametrize(
    ("tool", "sentinel"),
    [
        ("run_operation_plan_failure", "C:/not-a-real-place/run-operation-plan-sentinel"),
        ("execute_plan_failure", "C:/not-a-real-place/execute-plan-sentinel"),
    ],
)
def test_real_client_plan_failures_do_not_expose_engine_details(tool, sentinel):
    async def exercise():
        script = ROOT / "tests" / "fixtures" / "mcp_error_server.py"
        async with Client(_stdio_parameters(script), mode="legacy", read_timeout_seconds=30) as client:
            result = await client.call_tool(tool, {})
            assert result.is_error is False
            serialized = result.model_dump_json(by_alias=True)
            assert "operation failed" in serialized
            assert sentinel not in serialized

    _run(exercise())


def _raw_initialize(port, extra_headers=None):
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **(extra_headers or {}),
    }
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/mcp", body=json.dumps(INITIALIZE), headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def _assert_valid_json_control(port):
    status, headers, body = _raw_initialize(port)
    assert status == 200
    assert headers.get("content-type", "").startswith("application/json")
    assert "mcp-session-id" not in {name.lower() for name in headers}
    assert json.loads(body)["result"]["serverInfo"]["name"] == "mapsmith"


def test_http_rejects_invalid_host_with_valid_control():
    with _http_server() as port:
        _assert_valid_json_control(port)
        status, _, _ = _raw_initialize(port, {"Host": "invalid.example"})
        assert status == 421


def test_http_rejects_invalid_origin_with_valid_control():
    with _http_server() as port:
        _assert_valid_json_control(port)
        status, _, _ = _raw_initialize(port, {"Origin": "https://invalid.example"})
        assert status == 403
