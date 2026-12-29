"""Test-only MCP process for trusted and unexpected tool failures."""

import atexit
import tempfile
from dataclasses import replace
from pathlib import Path

import geopandas as gpd
from shapely.geometry import Point

from mapsmith import server
from mapsmith.errors import DomainValueError
from mapsmith.plans.models import Plan
from mapsmith.plans.registry import BINDINGS


@server._tool(annotations=server._READONLY)
def domain_failure() -> dict[str, str]:
    raise DomainValueError("C:/not-a-real-place/domain-sentinel")


@server._tool(annotations=server._READONLY)
def library_failure() -> dict[str, str]:
    raise ValueError("C:/not-a-real-place/library-sentinel")


@server._tool(annotations=server._READONLY)
def internal_failure() -> dict[str, str]:
    raise RuntimeError("C:/not-a-real-place/internal-sentinel")


_WORK_DIR = tempfile.TemporaryDirectory(prefix="mapsmith-mcp-plan-errors-")
atexit.register(_WORK_DIR.cleanup)
_INPUT = Path(_WORK_DIR.name) / "input.parquet"
gpd.GeoDataFrame(geometry=[Point(9.19, 45.46)], crs="EPSG:4326").to_parquet(_INPUT)
_ORIGINAL_BUFFER = BINDINGS["buffer_layer"]


def _fail_plan_at(sentinel):
    def fail(**kwargs):
        raise ValueError(sentinel)

    BINDINGS["buffer_layer"] = replace(_ORIGINAL_BUFFER, loader=lambda: fail)


def _arguments(name):
    return {
        "input_path": str(_INPUT),
        "distance_meters": 10,
        "output_path": str(Path(_WORK_DIR.name) / f"{name}.parquet"),
    }


@server._tool(annotations=server._READONLY)
def run_operation_plan_failure() -> dict:
    sentinel = "C:/not-a-real-place/run-operation-plan-sentinel"
    _fail_plan_at(sentinel)
    return server.run_operation("buffer_layer", _arguments("run-operation"))


@server._tool(annotations=server._READONLY)
def execute_plan_failure() -> dict:
    sentinel = "C:/not-a-real-place/execute-plan-sentinel"
    _fail_plan_at(sentinel)
    plan = Plan.model_validate(
        {
            "goal": "exercise unexpected engine failure",
            "steps": [
                {"id": "buffer", "operation": "buffer_layer", "arguments": _arguments("execute-plan")}
            ],
        }
    )
    return server.execute_plan(plan)


if __name__ == "__main__":
    server.main()
