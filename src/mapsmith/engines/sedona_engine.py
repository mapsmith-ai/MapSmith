"""SedonaDB engine: heavy overlays, distance joins, KNN — 10-180x on benchmarks.

Optional dependency (`pip install mapsmith[sedona]`). In-process Rust engine
(Arrow/DataFusion). API is pre-1.0: this wrapper stays deliberately thin.
"""

from __future__ import annotations

from typing import Any

from .. import limits, readers, verify
from ..provenance import InputRecord, ProvenanceRecord


def _engine_info() -> dict[str, str]:
    import sedonadb  # the wheel behind apache-sedona[db]

    return {"name": "sedonadb", "version": getattr(sedonadb, "__version__", "unknown")}


def _restore_crs_declaration(output_path: str, crs: str) -> None:
    """Put the input's CRS declaration back into a SedonaDB GeoParquet output.

    SedonaDB 0.4.1 writes the geo metadata without the `crs` key, which the
    format reads as the OGC:CRS84 default: a layer declared EPSG:4326 would
    read back as a different CRS and fail `crs_matches`. A join does not
    transform coordinates, so the output keeps the left input's declaration.
    The rewrite streams row batches, and runs only where SedonaDB declared
    nothing itself — a different declared CRS would be a real defect to
    surface, not one to overwrite.
    """
    if crs == verify.UNKNOWN_CRS or not output_path.lower().endswith(".parquet"):
        return
    import json
    import os
    import tempfile
    from pathlib import Path

    import pyarrow.parquet as pq
    from pyproj import CRS

    reader = pq.ParquetFile(output_path)
    metadata = dict(reader.schema_arrow.metadata or {})
    geo = json.loads(metadata.get(b"geo", b"{}"))
    primary = geo.get("primary_column")
    column = geo.get("columns", {}).get(primary) if primary else None
    if column is None or "crs" in column:
        reader.close()
        return
    column["crs"] = CRS.from_user_input(crs).to_json_dict()
    metadata[b"geo"] = json.dumps(geo).encode()
    descriptor, temporary = tempfile.mkstemp(
        dir=Path(output_path).parent, prefix=f".{Path(output_path).name}.", suffix=".tmp"
    )
    os.close(descriptor)
    try:
        with pq.ParquetWriter(
            temporary, reader.schema_arrow.with_metadata(metadata)
        ) as writer:
            for batch in reader.iter_batches():
                writer.write_batch(batch)
        reader.close()
        Path(temporary).replace(output_path)
    finally:
        reader.close()
        Path(temporary).unlink(missing_ok=True)


def spatial_join(
    left_path: str, right_path: str, output_path: str, predicate: str = "intersects"
) -> dict[str, Any]:
    """Spatial join on SedonaDB. Keeps left columns (right attributes omitted).

    Note: inner join semantics — a left feature is repeated once per match,
    like GeoPandas sjoin. Recorded in the provenance manifest.
    """
    import sedona.db

    predicates = {"intersects": "ST_Intersects", "within": "ST_Within", "contains": "ST_Contains"}
    if predicate not in predicates:
        raise ValueError(f"predicate must be one of {sorted(predicates)}, got {predicate!r}")

    sd = sedona.db.connect()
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
        engine=_engine_info(),
    )
    record.crs_decisions = {
        "analysis_crs": left_crs,
        "reason": "SedonaDB joins in the shared input CRS "
        "(the router only takes this path when both inputs already match)",
    }

    def _load(path: str, view: str) -> tuple[float, float, int]:
        # As in the DuckDB join: the engine streams, the read-back does not.
        # The counting pass that prices the per-row cost is also the one that
        # refuses an input the engine may not read.
        cost = readers.estimated_row_bytes(path)
        if str(path).lower().endswith(".parquet"):
            sd.read_parquet(path).to_view(view)
        else:
            sd.read_pyogrio(path).to_view(view)
        return cost

    left_value, left_numbers, left_disk = _load(left_path, "l")
    _right_value, _right_numbers, right_disk = _load(right_path, "r")
    fn = predicates[predicate]
    # Counted before anything is written, like the DuckDB path: the fan-out is
    # priced against what the inputs pay for. Only the left side's columns are
    # written (SELECT l.*), so only its per-row cost prices a row — but both
    # sides' sizes entitle the call.
    count = sd.sql(
        "SELECT count(*) FROM l JOIN r ON " + f"{fn}(l.geometry, r.geometry)"
    ).to_pandas()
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
    # The write stays inside the audit context: if it or the empty-input counts
    # raise, the manifest records the attempt instead of losing it.
    with verify.audit_on_failure(record, output_path, []):
        result = sd.sql(f"SELECT l.* FROM l JOIN r ON {fn}(l.geometry, r.geometry)")
        result.to_parquet(output_path)
        _restore_crs_declaration(output_path, left_crs)
        # only when the result is empty: a non-empty join already proves the inputs
        # were populated, and each count is another distributed job
        inputs_populated = feature_count > 0 or all(
            int(sd.sql(f"SELECT count(*) FROM {view}").to_pandas().iloc[0, 0]) > 0
            for view in ("l", "r")
        )
    # through audited() like every other writer: the verification reads the
    # output back, and that read can refuse a file the server cannot afford to
    # hold — the manifest has to exist even then, or the one error message that
    # explains the refusal would leave no audit trail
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
