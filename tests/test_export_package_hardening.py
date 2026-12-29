"""Hardening tests for the export package: the three reviews of 2026-12-05.

Each test names the defect it pins, because every one of them was first
reproduced by a reviewer, not imagined.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

gpd = pytest.importorskip("geopandas")
pyogrio = pytest.importorskip("pyogrio")


def _points(path: Path, crs: str = "EPSG:32633") -> Path:
    from shapely.geometry import Point

    path.parent.mkdir(parents=True, exist_ok=True)
    gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[Point(500000, 5000000), Point(500100, 5000100)],
        crs=crs,
    ).to_parquet(path)
    return path


def _manifest_for(source: Path, checks: list[dict], sha256: str | None = None) -> None:
    from mapsmith.provenance import dataset_sha256

    source.with_name(source.name + ".provenance.json").write_text(
        json.dumps(
            {
                "spec_version": "1.0.0-draft.12",
                "operation": "buffer_layer",
                "parameters": {},
                "inputs": [],
                "output": {
                    "path": str(source),
                    "sha256": sha256 if sha256 is not None else dataset_sha256(source),
                },
                "engine": {"name": "mapsmith", "version": "0.13.1"},
                "verification": checks,
                "started_at": "2026-12-05T08:00:00Z",
                "finished_at": "2026-12-05T08:00:01Z",
            }
        ),
        encoding="utf-8",
    )


def _status_of(source: Path, out: Path) -> str:
    from mapsmith import export

    result = export.export_package([str(source)], str(out))
    return result["layers"][0]["status"]


def test_verified_requires_a_critical_check_that_passed(tmp_path):
    # run_sql's shape: only non-critical checks. Not a defect, not verified.
    source = _points(tmp_path / "a.parquet")
    _manifest_for(source, [{"name": "crs_present", "passed": True, "critical": False}])
    assert _status_of(source, tmp_path / "pkg") == "unchecked"


def test_a_non_critical_failure_is_not_a_verified_layer(tmp_path):
    source = _points(tmp_path / "a.parquet")
    _manifest_for(source, [{"name": "crs_present", "passed": False, "critical": False}])
    assert _status_of(source, tmp_path / "pkg") == "unchecked"


def test_a_missing_passed_property_is_not_a_pass(tmp_path):
    source = _points(tmp_path / "a.parquet")
    _manifest_for(source, [{"name": "crs_matches", "critical": True}])
    assert _status_of(source, tmp_path / "pkg") == "failed"


def test_a_manifest_for_other_bytes_is_stale_not_verified(tmp_path):
    source = _points(tmp_path / "a.parquet")
    _manifest_for(source, [{"name": "result_not_empty", "passed": True}], sha256="0" * 64)
    assert _status_of(source, tmp_path / "pkg") == "stale_provenance"


def test_a_manifest_with_matching_digest_and_critical_pass_is_verified(tmp_path):
    source = _points(tmp_path / "a.parquet")
    _manifest_for(source, [{"name": "result_not_empty", "passed": True}])
    assert _status_of(source, tmp_path / "pkg") == "verified"


def test_duplicate_destination_names_are_refused_before_anything_is_written(tmp_path):
    from mapsmith import export

    first = _points(tmp_path / "one" / "wells.parquet")
    second = _points(tmp_path / "two" / "wells.parquet")
    with pytest.raises(ValueError, match="same name|duplicate|collision"):
        export.export_package([str(first), str(second)], str(tmp_path / "pkg"))
    assert not (tmp_path / "pkg").exists()


def test_an_input_inside_the_package_cannot_be_overwritten(tmp_path):
    from mapsmith import export

    pkg = tmp_path / "pkg"
    source = _points(pkg / "data" / "wells.parquet")
    with pytest.raises(ValueError, match="input|source|inside|itself"):
        export.export_package([str(source)], str(pkg))


def test_a_symlinked_data_subdirectory_is_refused(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    outside = tmp_path / "outside"
    outside.mkdir()
    out = tmp_path / "pkg"
    out.mkdir()
    try:
        (out / "data").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink on this machine: {exc}")
    with pytest.raises(ValueError, match="symlink|junction|link"):
        export.export_package([str(source)], str(out))


def test_no_local_path_survives_anywhere_in_the_package(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    # A run_sql-flavoured manifest: paths in parameters, in the SQL text,
    # in a check detail and in a note — not only in inputs[].path.
    _manifest_for(
        source,
        [
            {
                "name": "crs_present",
                "passed": True,
                "critical": True,
                "detail": f"read from {source}",
            }
        ],
    )
    manifest_path = source.with_name(source.name + ".provenance.json")
    record = json.loads(manifest_path.read_text(encoding="utf-8"))
    record["parameters"] = {
        "input_paths": [str(source)],
        "query": f"SELECT * FROM read_parquet('{source}')",
    }
    record["notes"] = [f"read back at {source}"]
    manifest_path.write_text(json.dumps(record), encoding="utf-8")

    out = tmp_path / "pkg"
    export.export_package([str(source)], str(out))

    for file in out.rglob("*"):
        if file.is_file():
            content = file.read_bytes()
            assert str(tmp_path) not in content.decode("utf-8", errors="replace"), file.name
            assert str(tmp_path).replace("\\", "\\\\") not in content.decode(
                "utf-8", errors="replace"
            ), file.name
            # Manifests are written with forward slashes on every host:
            # checking only the backslash form would pass on Windows by accident.
            assert str(tmp_path).replace("\\", "/") not in content.decode(
                "utf-8", errors="replace"
            ), file.name


def test_the_exported_html_is_offline_by_construction(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "pkg"
    export.export_package([str(source)], str(out))
    html = (out / "index.html").read_text(encoding="utf-8")
    assert 'default-src' in html  # a CSP that forbids network, not a promise
    assert "__MAPSMITH_STATIC__" in html
    # the static flag must be set BEFORE the panel's own script runs
    assert html.index("__MAPSMITH_STATIC__") < html.index("ui/initialize")


def test_filegdb_refuses_int64_values_that_float64_would_change(tmp_path):
    from mapsmith import export

    target = tmp_path / "big.parquet"
    gpd.GeoDataFrame(
        {"misura": [2**53, 2**53 + 1]},
        geometry=[_point(0), _point(1)],
        crs="EPSG:32633",
    ).to_parquet(target)
    with pytest.raises(ValueError, match="silent numeric change"):
        export.export_package([str(target)], str(tmp_path / "pkg"), vector_format="filegdb")


def _point(x):
    from shapely.geometry import Point

    return Point(500000 + x * 100, 5000000)


def test_shapefile_dtype_coercions_are_declared(tmp_path):
    import pandas as pd

    from mapsmith import export

    target = tmp_path / "times.parquet"
    gpd.GeoDataFrame(
        {"quando": pd.to_datetime(["2026-01-01", "2026-01-02"])},
        geometry=[_point(0), _point(1)],
        crs="EPSG:32633",
    ).to_parquet(target)
    result = export.export_package([str(target)], str(tmp_path / "pkg"), vector_format="shp")
    losses = result["layers"][0]["losses"]
    assert losses.get("dtype_coercions"), losses


def test_a_failed_write_still_leaves_a_manifest(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")

    def broken_write(*args, **kwargs):
        (tmp_path / "pkg" / "data").mkdir(parents=True, exist_ok=True)
        (tmp_path / "pkg" / "data" / "wells.shp").write_bytes(b"partial")
        raise RuntimeError("disk full after the header")

    import mapsmith.export as module

    original = module._write_vector_with_driver
    module._write_vector_with_driver = broken_write
    try:
        with pytest.raises(RuntimeError, match="disk full"):
            export.export_package([str(source)], str(tmp_path / "pkg"), vector_format="shp")
    finally:
        module._write_vector_with_driver = original
    manifests = list((tmp_path / "pkg").rglob("*provenance.json"))
    assert manifests, "a failed write must still leave its audit record"


def test_the_package_is_a_lineage_resolvable_layout(tmp_path):
    from mapsmith import export
    from mapsmith.lineage import lineage

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "pkg"
    export.export_package([str(source)], str(out))

    produced = out / "data" / "wells.gpkg"
    sidecar = out / "data" / "wells.gpkg.provenance.json"
    assert sidecar.exists(), "the derivative manifest must sit beside the data, or no resolver finds it"
    walk = lineage(str(produced), scan_root=str(out))
    assert walk["steps"], "the recipient can walk at least the export step"


def test_the_html_embeds_the_normalized_manifests(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "pkg"
    export.export_package([str(source)], str(out))
    html = (out / "index.html").read_text(encoding="utf-8")
    assert "x-mapsmith:normalized_paths" in html
    assert "export_map_package" in html


def test_an_unpreviewable_layer_does_not_lose_the_package(tmp_path):
    from mapsmith import export

    target = tmp_path / "empty.parquet"
    gpd.GeoDataFrame({"name": []}, geometry=[], crs="EPSG:32633").to_parquet(target)
    result = export.export_package([str(target)], str(tmp_path / "pkg"))
    assert (tmp_path / "pkg" / "EXPORT.json").exists()
    assert result["warnings"], "an unavailable preview must be a warning, not a crash"


def test_the_catalogue_entry_has_two_english_examples_and_no_generic_phrasing():
    from mapsmith import catalog

    entry = next(op for op in catalog.OPERATIONS if op["name"] == "export_map_package")
    assert len(entry["examples"]) >= 2
    for example in entry["examples"]:
        assert example["goal"].isascii(), "public artefacts are in English"
    assert "send the map to a client" not in entry["phrasings"]


def test_preview_failure_does_not_disclose_internal_details(tmp_path, monkeypatch):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    sentinel = "C:/private/preview-sentinel"

    def fail(paths):
        raise RuntimeError(sentinel)

    monkeypatch.setattr(export.preview, "map_preview", fail)
    result = export.export_package([str(source)], str(tmp_path / "pkg"))

    assert result["warnings"] == ["preview unavailable for wells.parquet"]
    assert sentinel not in json.dumps(result)


def test_lineage_failure_does_not_disclose_internal_details_in_package(tmp_path, monkeypatch):
    from mapsmith import export, lineage

    source = _points(tmp_path / "wells.parquet")
    sentinel = "C:/private/lineage-sentinel"

    def fail(path, **kwargs):
        raise RuntimeError(sentinel)

    monkeypatch.setattr(lineage, "lineage", fail)
    result = export.export_package([str(source)], str(tmp_path / "pkg"))

    html = Path(result["index_html"]).read_text(encoding="utf-8")
    assert "lineage unavailable" in html
    assert sentinel not in html
