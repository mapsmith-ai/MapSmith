"""Process bootstrap shared by the MCP server and spawned durable attempts."""

from . import crs_policy, workspace


def prepare_runtime() -> None:
    crs_policy.pin_search_paths_under_workspace()
    workspace.confine_working_directory()
    crs_policy.network_off_under_workspace()
