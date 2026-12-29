"""MapSmith's server contract on the MCP SDK 2 boundary."""

import ast
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from mapsmith import server


def test_server_uses_mcp_server():
    assert isinstance(server.mcp, MCPServer)


def test_stdio_run_has_no_http_options(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_HTTP", False)
    monkeypatch.setattr(server.crs_policy, "pin_search_paths_under_workspace", lambda: None)
    monkeypatch.setattr(server.crs_policy, "network_off_under_workspace", lambda: None)
    monkeypatch.setattr(server.workspace, "confine_working_directory", lambda: None)
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: calls.append(kwargs))

    server.main()

    assert calls == [{"transport": "stdio"}]


def test_http_run_preserves_stateless_json_and_transport_security(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_HTTP", True)
    monkeypatch.setattr(server, "_HOST", "0.0.0.0")
    monkeypatch.setenv("MAPSMITH_PORT", "9123")
    monkeypatch.setattr(server.crs_policy, "pin_search_paths_under_workspace", lambda: None)
    monkeypatch.setattr(server.crs_policy, "network_off_under_workspace", lambda: None)
    monkeypatch.setattr(server.workspace, "confine_working_directory", lambda: None)
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: calls.append(kwargs))

    server.main()

    assert len(calls) == 1
    options = calls[0]
    assert options["transport"] == "streamable-http"
    assert options["host"] == "0.0.0.0"
    assert options["port"] == 9123
    assert options["streamable_http_path"] == "/mcp"
    assert options["stateless_http"] is True
    assert options["json_response"] is True
    security = options["transport_security"]
    assert isinstance(security, TransportSecuritySettings)
    assert security.enable_dns_rebinding_protection is True
    assert set(options) == {
        "transport",
        "host",
        "port",
        "streamable_http_path",
        "stateless_http",
        "json_response",
        "transport_security",
    }


@pytest.mark.parametrize("kind", ["value", "type"])
def test_domain_errors_remain_builtin_compatible(kind):
    from mapsmith.errors import DomainTypeError, DomainValueError

    domain_type, builtin = (
        (DomainValueError, ValueError) if kind == "value" else (DomainTypeError, TypeError)
    )
    with pytest.raises(builtin, match="expected domain failure"):
        raise domain_type("expected domain failure")


@pytest.mark.parametrize("kind", ["value", "type"])
def test_domain_errors_become_readable_tool_errors(kind):
    from mapsmith.errors import DomainTypeError, DomainValueError

    domain_type = DomainValueError if kind == "value" else DomainTypeError
    sentinel = f"actionable-{kind}-error"

    def fail():
        raise domain_type(sentinel)

    with pytest.raises(ToolError) as caught:
        server._invoke_tool(fail)
    assert str(caught.value) == sentinel


@pytest.mark.parametrize("error_type", [ValueError, TypeError, RuntimeError])
def test_untrusted_errors_keep_sdk_sanitization(error_type):
    sentinel = f"C:/private/{error_type.__name__}-sentinel"

    def fail():
        raise error_type(sentinel)

    with pytest.raises(error_type) as caught:
        server._invoke_tool(fail)
    assert str(caught.value) == sentinel
    assert not isinstance(caught.value, ToolError)


def test_intentional_builtin_value_and_type_errors_are_domain_typed():
    root = Path(__file__).resolve().parent.parent / "src" / "mapsmith"
    violations = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
                continue
            if isinstance(node.exc.func, ast.Name) and node.exc.func.id in {"ValueError", "TypeError"}:
                violations.append(f"{path.relative_to(root)}:{node.lineno}:{node.exc.func.id}")
    assert violations == []


def test_tool_wrapper_preserves_direct_function_and_registers_wrapper(monkeypatch):
    registered = []

    def register(**kwargs):
        assert kwargs["annotations"] is server._READONLY

        def decorate(wrapped):
            registered.append(wrapped)
            return wrapped

        return decorate

    monkeypatch.setattr(server.mcp, "tool", register)

    def sample(value: str) -> str:
        return value.upper()

    returned = server._tool(annotations=server._READONLY)(sample)

    assert returned is sample
    assert returned("map") == "MAP"
    assert len(registered) == 1
    assert registered[0] is not sample
    assert registered[0]("map") == "MAP"


def test_synchronous_tool_invocations_are_serialized():
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()

    def first():
        first_entered.set()
        if not release_first.wait(2):
            raise TimeoutError("first invocation was not released")

    def second():
        second_entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(server._invoke_tool, first)
        assert first_entered.wait(1)
        second_future = pool.submit(server._invoke_tool, second)
        assert not second_entered.wait(0.2)
        release_first.set()
        first_future.result(timeout=2)
        second_future.result(timeout=2)
    assert second_entered.is_set()


def test_verification_error_remains_actionable_at_the_mcp_boundary():
    from mapsmith.verify import VerificationError

    def fail():
        raise VerificationError("critical verification failed", operation="buffer_layer", failures=())

    with pytest.raises(ToolError, match="critical verification failed"):
        server._invoke_tool(fail)


def test_engine_unavailable_remains_actionable_at_the_mcp_boundary():
    from mapsmith.engines import dispatch

    with pytest.raises(ToolError, match="not available"):
        server._invoke_tool(dispatch.pick, dispatch.Workload.SQL, "missing-engine")


def test_optional_dependency_guidance_remains_actionable():
    from mapsmith.errors import DomainImportError

    def fail():
        raise DomainImportError("pip install mapsmith[raster]")

    with pytest.raises(ToolError, match=r"pip install mapsmith\[raster\]"):
        server._invoke_tool(fail)


def test_sql_crs_wrapper_does_not_promote_internal_error_text(monkeypatch):
    from mapsmith import crs_policy, sql_policy

    sentinel = "C:/private/crs-wrapper-sentinel"

    def fail(value, **kwargs):
        raise RuntimeError(sentinel)

    monkeypatch.setattr(crs_policy, "parse", fail)
    with pytest.raises(ToolError) as caught:
        server._invoke_tool(sql_policy._check_crs_text, "ST_Transform()", "not-a-crs")
    assert sentinel not in str(caught.value)
    assert "could not read" in str(caught.value)


def test_parquet_type_wrapper_does_not_promote_internal_error_text():
    from mapsmith import crs_policy

    sentinel = "C:/private/parquet-type-sentinel"

    class BrokenLogical:
        def to_json(self):
            raise RuntimeError(sentinel)

    class Column:
        logical_type = BrokenLogical()

    class Schema:
        def __len__(self):
            return 1

        def column(self, index):
            return Column()

    class Parquet:
        schema = Schema()

    with pytest.raises(ToolError) as caught:
        server._invoke_tool(crs_policy._native_parquet_crs_texts, Parquet(), {})
    assert sentinel not in str(caught.value)
    assert "could not be read" in str(caught.value)


def test_glob_wrapper_does_not_promote_internal_error_text():
    from mapsmith import sql_policy

    sentinel = "C:/private/glob-sentinel"

    class Connection:
        def execute(self, *args):
            raise RuntimeError(sentinel)

    with pytest.raises(ToolError) as caught:
        server._invoke_tool(sql_policy._expand_paths, "*.parquet", Connection())
    assert sentinel not in str(caught.value)
    assert "could not be expanded" in str(caught.value)


def test_crs_verdict_does_not_return_internal_error_text(monkeypatch):
    from mapsmith import crs_policy

    sentinel = "C:/private/crs-verdict-sentinel"

    def fail(value, **kwargs):
        raise RuntimeError(sentinel)

    monkeypatch.setattr(crs_policy, "parse", fail)
    crs_policy._verdict.cache_clear()
    verdict = crs_policy._verdict("not-a-crs")
    assert verdict is not None
    assert sentinel not in verdict
    assert "could not read" in verdict
