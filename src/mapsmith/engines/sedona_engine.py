"""SedonaDB engine: heavy overlays, distance joins, KNN — 10-180x on benchmarks.

Optional dependency (`pip install mapsmith[sedona]`). In-process Rust engine
(Arrow/DataFusion) — but it runs in a WORKER PROCESS here, never in the MCP
server itself: geoarrow-types registers its pyarrow extension types on the
first query and rejects integer CRS declarations, and a Rust crash would take
the host down. The parent only orchestrates and verifies; see sedona_worker.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .. import readers, verify, workspace
from ..errors import DomainValueError
from ..provenance import InputRecord, ProvenanceRecord

_WORKER_TIMEOUT_SECONDS = 600


def _sedonadb_version() -> str:
    """The installed version without importing the engine (no parent pollution)."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("sedonadb")
    except PackageNotFoundError:
        return "unknown"


def spatial_join(
    left_path: str, right_path: str, output_path: str, predicate: str = "intersects"
) -> dict[str, Any]:
    """Spatial join on SedonaDB. Keeps left columns (right attributes omitted).

    The join runs in sedona_worker (child process); the parent builds the
    provenance record, verifies the output back, and enforces — the same
    order as every other writer.
    """
    predicates = {"intersects": "ST_Intersects", "within": "ST_Within", "contains": "ST_Contains"}
    if predicate not in predicates:
        raise DomainValueError(f"predicate must be one of {sorted(predicates)}, got {predicate!r}")

    left_crs = verify.probe_crs(left_path)
    record = ProvenanceRecord(
        operation="spatial_join",
        parameters={"predicate": predicate, "engine": "sedonadb", "columns": "left-only"},
        inputs=[
            InputRecord.from_path(left_path, crs=left_crs, argument="left_path"),
            InputRecord.from_path(
                right_path, crs=verify.probe_crs(right_path), argument="right_path"
            ),
        ],
        engine={"name": "sedonadb", "version": _sedonadb_version()},
    )
    record.crs_decisions = {
        "analysis_crs": left_crs,
        "reason": "SedonaDB joins in the shared input CRS "
        "(the router only takes this path when both inputs already match)",
    }
    # Refused before spawning anything, and counted ONCE here: the child gets
    # the costs in its spec instead of reading every input twice.
    left_cost = readers.estimated_row_bytes(left_path)
    right_cost = readers.estimated_row_bytes(right_path)

    root = workspace.root()
    with tempfile.TemporaryDirectory(prefix="mapsmith-sedona-", dir=str(root) if root else None) as work:
        spec_path = Path(work) / "spec.json"
        result_path = Path(work) / "result.json"
        spec_path.write_text(
            json.dumps(
                {
                    "left_path": left_path,
                    "right_path": right_path,
                    "output_path": output_path,
                    "predicate": predicate,
                    "left_crs": left_crs,
                    "left_cost": list(left_cost),
                    "right_cost": list(right_cost),
                }
            ),
            encoding="utf-8",
        )
        # The audit covers every failure of the child; only a REFUSAL that
        # arrived with exit code 0 is re-raised outside it, because a refused
        # write leaves no file and no manifest (the DuckDB pre-count rule).
        with verify.audit_on_failure(record, output_path, []):
            proc = subprocess.run(
                [sys.executable, "-m", "mapsmith.engines.sedona_worker", str(spec_path), str(result_path)],
                capture_output=True,
                text=True,
                check=False,
                cwd=work,
                shell=False,
                timeout=_WORKER_TIMEOUT_SECONDS,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"the Sedona worker exited with {proc.returncode}: {proc.stderr[-800:]}"
                )
            if not result_path.exists():
                raise RuntimeError("the Sedona worker exited 0 without writing its outcome")
            outcome = json.loads(result_path.read_text(encoding="utf-8"))
            status = outcome.get("status")
            if status not in ("ok", "refused", "error"):
                raise RuntimeError(f"unknown worker outcome: {outcome!r}")
            if status == "error":
                raise RuntimeError(f"Sedona worker: {outcome.get('message', 'unspecified error')}")
            if status == "ok":
                # Validated here, inside the audit: a malformed success is an
                # error with a record, not a KeyError outside it.
                feature_count = outcome["feature_count"]
                inputs_populated = outcome["inputs_populated"]
                if not isinstance(feature_count, int) or not isinstance(inputs_populated, bool):
                    raise RuntimeError(f"malformed worker outcome: {outcome!r}")
                record.engine = {
                    "name": "sedonadb",
                    "version": outcome.get("sedonadb_version", "unknown"),
                }
        if outcome["status"] == "refused":
            raise DomainValueError(outcome["message"])
    # The verification reads the output back, and that read can refuse a file
    # the server cannot afford to hold — the manifest has to exist even then.
    manifest, extras = verify.audited(
        record,
        output_path,
        operation="spatial_join",
        checks_fn=lambda: verify.verify_vector_output(
            output_path,
            expect_crs=left_crs if left_crs != verify.UNKNOWN_CRS else None,
            on_empty="warn" if inputs_populated else "ignore",
        ),
        repair=False,  # the join's geometry comes straight from the inputs
    )
    return {
        "output": str(output_path),
        "feature_count": feature_count,
        "provenance": manifest,
        "verified": True,
        **extras,
    }
