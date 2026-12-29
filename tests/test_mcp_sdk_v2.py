"""MapSmith's server contract on the MCP SDK 2 boundary."""

from mcp.server.mcpserver import MCPServer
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
