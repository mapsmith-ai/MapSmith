"""Sedona as a worker process: the parent must stay unpolluted (06/12/2026).

The integration tests need the extra; the protocol and crash tests do not —
they fake the child, and run in every environment, because the audit rules
they pin are the whole point of the boundary.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

gpd = pytest.importorskip("geopandas")


def _points(path: Path) -> Path:
    from shapely.geometry import Point

    gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[Point(500000, 5000000), Point(500100, 5000100)],
        crs="EPSG:32633",
    ).to_parquet(path)
    return path


def _srid_v2(path: Path) -> Path:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("LOAD spatial")
    con.execute(
        f"COPY (SELECT ST_SetCRS(ST_Buffer(ST_Point(9, 45), 0.1), 'srid:5070') AS geom) "
        f"TO '{str(path).replace(chr(92), '/')}' (FORMAT parquet, geoparquet_version 'V2')"
    )
    return path


def test_the_sedona_join_leaves_the_parent_process_unpolluted(tmp_path):
    pytest.importorskip("sedonadb")
    import pyarrow as pa

    from mapsmith import readers
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "l.parquet")
    right = _points(tmp_path / "r.parquet")
    out = tmp_path / "joined.parquet"
    sedona_engine.spatial_join(str(left), str(right), str(out))

    # The child's geoarrow registration must not exist here: geoarrow.wkb is
    # not registered in this process even after the join.
    with pytest.raises(KeyError):
        pa.unregister_extension_type("geoarrow.wkb")

    # And a file whose CRS declaration geoarrow could not parse is still read
    # by OUR code: no geoarrow error surfaces, the frame comes back.
    target = _srid_v2(tmp_path / "unresolved.parquet")
    frame = readers.read_vector(str(target))
    assert frame is not None


def test_the_worker_join_is_verified_and_records_provenance(tmp_path):
    pytest.importorskip("sedonadb")
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "l.parquet")
    right = _points(tmp_path / "r.parquet")
    out = tmp_path / "joined.parquet"
    result = sedona_engine.spatial_join(str(left), str(right), str(out))

    assert out.exists()
    assert result["feature_count"] == 2  # two distinct points, self-join
    record = json.loads(Path(result["provenance"]).read_text(encoding="utf-8"))
    assert record["operation"] == "spatial_join"
    assert record["engine"]["name"] == "sedonadb"
    assert record["engine"]["version"] != "unknown"


def _fake_child(outcome: dict, returncode: int = 0):
    def run(cmd, **kwargs):
        Path(cmd[-1]).write_text(json.dumps(outcome), encoding="utf-8")

        class Process:
            pass

        process = Process()
        process.returncode = returncode
        process.stderr = "native crash"
        return process

    return run


def test_a_worker_crash_still_leaves_the_audit_record(tmp_path, monkeypatch):
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "l.parquet")
    right = _points(tmp_path / "r.parquet")
    out = tmp_path / "joined.parquet"

    class DeadProcess:
        returncode = 1
        stderr = "segmentation fault in the Rust engine"

    monkeypatch.setattr(sedona_engine.subprocess, "run", lambda *a, **k: DeadProcess())
    with pytest.raises(RuntimeError, match="worker"):
        sedona_engine.spatial_join(str(left), str(right), str(out))
    manifests = list(tmp_path.glob("*.provenance.json"))
    assert manifests, "a crashed worker must leave its audit record"
    record = json.loads(manifests[0].read_text(encoding="utf-8"))
    from importlib.util import find_spec

    if find_spec("sedonadb") is not None:
        assert record["engine"]["version"] != "unknown"
    else:
        assert record["engine"]["version"] == "unknown"


def test_a_nonzero_exit_is_an_error_even_when_an_outcome_exists(tmp_path, monkeypatch):
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "l.parquet")
    right = _points(tmp_path / "r.parquet")
    out = tmp_path / "joined.parquet"
    monkeypatch.setattr(
        sedona_engine.subprocess,
        "run",
        _fake_child({"status": "refused", "message": "would write too many rows"}, returncode=-11),
    )
    with pytest.raises(RuntimeError, match="exited"):
        sedona_engine.spatial_join(str(left), str(right), str(out))
    assert list(tmp_path.glob("*.provenance.json")), "a crash is never a refusal"


def test_an_unknown_outcome_is_an_error_with_a_record(tmp_path, monkeypatch):
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "l.parquet")
    right = _points(tmp_path / "r.parquet")
    out = tmp_path / "joined.parquet"
    monkeypatch.setattr(sedona_engine.subprocess, "run", _fake_child({"status": "whatever"}))
    with pytest.raises(RuntimeError, match="unknown worker outcome"):
        sedona_engine.spatial_join(str(left), str(right), str(out))
    assert list(tmp_path.glob("*.provenance.json"))


def test_a_clean_refusal_leaves_no_file_and_no_manifest(tmp_path, monkeypatch):
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "l.parquet")
    right = _points(tmp_path / "r.parquet")
    out = tmp_path / "joined.parquet"
    monkeypatch.setattr(
        sedona_engine.subprocess,
        "run",
        _fake_child({"status": "refused", "message": "would write about 9000000 rows"}),
    )
    with pytest.raises(ValueError, match="rows"):
        sedona_engine.spatial_join(str(left), str(right), str(out))
    assert not out.exists()
    assert not list(tmp_path.glob("*.provenance.json"))


def test_a_value_error_after_the_write_is_an_error_not_a_refusal(tmp_path, monkeypatch):
    from mapsmith.engines import sedona_worker

    def fake_run(spec):
        Path(spec["output_path"]).write_bytes(b"partial")
        raise ValueError("the writer failed after writing")

    monkeypatch.setattr(sedona_worker, "run", fake_run)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"output_path": str(tmp_path / "out.parquet")}), encoding="utf-8")
    result = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["worker", str(spec), str(result)])
    sedona_worker.main()
    outcome = json.loads(result.read_text(encoding="utf-8"))
    assert outcome["status"] == "error"


def test_a_pre_write_value_error_is_a_refusal(tmp_path, monkeypatch):
    from mapsmith.engines import sedona_worker

    def fake_run(spec):
        raise sedona_worker.WriteRefused("the join would write about 9000000 rows")

    monkeypatch.setattr(sedona_worker, "run", fake_run)
    spec = tmp_path / "spec.json"
    spec.write_text("{}", encoding="utf-8")
    result = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["worker", str(spec), str(result)])
    sedona_worker.main()
    outcome = json.loads(result.read_text(encoding="utf-8"))
    assert outcome["status"] == "refused"
