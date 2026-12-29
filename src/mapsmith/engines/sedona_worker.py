"""SedonaDB worker: the join runs in a CHILD process, deliberately.

geoarrow-types registers its pyarrow extension types on the first SedonaDB
query, and its CRS parser rejects the integer CRS declarations DuckDB's V2
writer emits; a crash of the Rust engine would take the host down with it.
Both belong to the child. The parent never imports sedonadb, so an MCP server
that uses the Sedona path keeps reading GeoParquet the way MapSmith does.

The child speaks through two JSON files: a job spec in, an outcome out.
A refusal is reported separately from an error, because a refused write must
leave no file and no manifest, exactly like the DuckDB pre-count path.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from .. import crs_policy, limits, verify
from ..errors import DomainTypeError, DomainValueError


class WriteRefused(ValueError):
    """A refusal decided BEFORE any byte was written — and only then.

    A ValueError raised after the write started is an error with an audit
    trail, not a refusal: the protocol must never confuse the two, or an
    output already on disk would lose its manifest.
    """


def _restore_crs_declaration(output_path: str, crs: str) -> None:
    """Put the input's CRS declaration back into a SedonaDB GeoParquet output.

    SedonaDB 0.4.1 writes the geo metadata without the `crs` key, which the
    format reads as the OGC:CRS84 default. A join does not transform
    coordinates, so the output keeps the left input's declaration. The rewrite
    streams row batches, and runs only where SedonaDB declared nothing itself.
    """
    if crs == verify.UNKNOWN_CRS or not output_path.lower().endswith(".parquet"):
        return
    import pyarrow.parquet as pq

    reader = pq.ParquetFile(output_path)
    metadata = dict(reader.schema_arrow.metadata or {})
    geo = json.loads(metadata.get(b"geo", b"{}"))
    primary = geo.get("primary_column")
    column = geo.get("columns", {}).get(primary) if primary else None
    if column is None or "crs" in column:
        reader.close()
        return
    column["crs"] = crs_policy.parse(crs).to_json_dict()
    metadata[b"geo"] = json.dumps(geo).encode()
    descriptor, temporary = tempfile.mkstemp(
        dir=Path(output_path).parent, prefix=f".{Path(output_path).name}.", suffix=".tmp"
    )
    os.close(descriptor)
    try:
        with pq.ParquetWriter(temporary, reader.schema_arrow.with_metadata(metadata)) as writer:
            for batch in reader.iter_batches():
                writer.write_batch(batch)
        reader.close()
        Path(temporary).replace(output_path)
    finally:
        reader.close()
        Path(temporary).unlink(missing_ok=True)


def run(spec: dict[str, Any]) -> dict[str, Any]:
    """The join itself, with the pre-count refusal and the CRS restoration.

    Everything up to the write is the refusal zone: only there may a
    ValueError become WriteRefused. The costing arrives in the spec, computed
    once by the parent — no second counting pass here.
    """
    import sedona.db
    import sedonadb

    predicates = {"intersects": "ST_Intersects", "within": "ST_Within", "contains": "ST_Contains"}
    predicate = spec["predicate"]
    if predicate not in predicates:
        raise WriteRefused(f"predicate must be one of {sorted(predicates)}, got {predicate!r}")
    left_path, right_path, output_path = spec["left_path"], spec["right_path"], spec["output_path"]
    left_crs = spec["left_crs"]

    sd = sedona.db.connect()

    def _load(path: str, view: str) -> None:
        if str(path).lower().endswith(".parquet"):
            sd.read_parquet(path).to_view(view)
        else:
            sd.read_pyogrio(path).to_view(view)

    left_value, left_numbers, left_disk = spec["left_cost"]
    _right_value, _right_numbers, right_disk = spec["right_cost"]
    try:
        _load(left_path, "l")
        _load(right_path, "r")
        fn = predicates[predicate]
        # Counted before anything is written: the fan-out is priced against
        # what the inputs pay for. Only the left side's columns are written
        # (SELECT l.*), so only its per-row cost prices a row.
        count = sd.sql(f"SELECT count(*) FROM l JOIN r ON {fn}(l.geometry, r.geometry)").to_pandas()
        feature_count = int(count.iloc[0, 0])
        if feature_count:
            limits.refuse_too_costly_a_write(
                feature_count,
                feature_count * left_value,
                left_disk + right_disk,
                output_path,
                "spatial_join",
                number_bytes=feature_count * left_numbers,
            )
    except (DomainValueError, DomainTypeError) as exc:
        raise WriteRefused(str(exc)) from exc

    # From here on, every exception is an ERROR with an audit trail.
    result = sd.sql(f"SELECT l.* FROM l JOIN r ON {fn}(l.geometry, r.geometry)")
    result.to_parquet(output_path)
    _restore_crs_declaration(output_path, left_crs)
    # Only when the result is empty: a non-empty join already proves the
    # inputs were populated, and each count is another distributed job.
    inputs_populated = feature_count > 0 or all(
        int(sd.sql(f"SELECT count(*) FROM {view}").to_pandas().iloc[0, 0]) > 0
        for view in ("l", "r")
    )
    return {
        "feature_count": feature_count,
        "inputs_populated": bool(inputs_populated),
        "sedonadb_version": getattr(sedonadb, "__version__", "unknown"),
    }


def main() -> int:
    spec_path = Path(sys.argv[1])
    result_path = Path(sys.argv[2])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    try:
        outcome = run(spec)
    except WriteRefused as exc:
        result_path.write_text(json.dumps({"status": "refused", "message": str(exc)}), encoding="utf-8")
        return 0
    except Exception as exc:  # noqa: BLE001 — the child reports everything as data
        result_path.write_text(
            json.dumps({"status": "error", "message": str(exc), "traceback": traceback.format_exc()}),
            encoding="utf-8",
        )
        return 0
    result_path.write_text(json.dumps({"status": "ok", **outcome}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
