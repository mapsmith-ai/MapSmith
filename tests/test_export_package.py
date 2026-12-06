"""The export package: a defensible map artifact (design of 2026-12-05)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _raster(path: Path) -> Path:
    np = pytest.importorskip("numpy")
    pytest.importorskip("rasterio")
    import rasterio
    from rasterio.transform import from_origin

    data = np.fromfunction(lambda r, c: r * 10 + c, (10, 10)).astype("float32")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=10,
        height=10,
        count=1,
        dtype="float32",
        crs="EPSG:32633",
        transform=from_origin(500000, 5000000, 10, 10),
    ) as dst:
        dst.write(data, 1)
    return path


def test_export_copies_a_geotiff_and_writes_a_derivative_manifest(tmp_path):
    from mapsmith import export
    from mapsmith.provenance import dataset_sha256

    source = _raster(tmp_path / "dem.tif")
    out = tmp_path / "package"
    result = export.export_package([str(source)], str(out))

    copied = out / "data" / "dem.tif"
    assert copied.exists() and copied.read_bytes() == source.read_bytes()

    manifest = out / "data" / "dem.tif.provenance.json"
    record = json.loads(manifest.read_text(encoding="utf-8"))
    assert record["operation"] == "export_map_package"

    export_index = json.loads((out / "EXPORT.json").read_text(encoding="utf-8"))
    assert export_index["layers"][0]["sha256"] == dataset_sha256(copied)
    assert result["export_json"] == str(out / "EXPORT.json")
    assert export_index["layers"][0]["status"] == "no_provenance"


gpd = pytest.importorskip("geopandas")
pyogrio = pytest.importorskip("pyogrio")
shapely_point = pytest.importorskip("shapely.geometry")


def _points(path: Path, long_field: bool = False) -> Path:
    fields = {"name": ["a", "b", "c", "d"]}
    if long_field:
        fields["population_density_2020"] = [1.0, 2.0, 3.0, 4.0]
    gpd.GeoDataFrame(
        fields,
        geometry=[shapely_point.Point(500000 + i * 100, 5000000) for i in range(4)],
        crs="EPSG:32633",
    ).to_parquet(path)
    return path


def test_export_vector_default_gpkg_reuses_convert(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "package"
    export.export_package([str(source)], str(out))

    produced = out / "data" / "wells.gpkg"
    frame = pyogrio.read_dataframe(produced)
    assert len(frame) == 4
    assert frame.crs.to_epsg() == 32633


def test_export_filegdb_roundtrip(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "package"
    export.export_package([str(source)], str(out), vector_format="filegdb")

    produced = out / "data" / "wells.gdb"
    frame = pyogrio.read_dataframe(produced)
    assert len(frame) == 4
    assert frame.crs.to_epsg() == 32633


def test_export_shapefile_declares_truncated_fields(tmp_path):
    from mapsmith import export

    source = _points(tmp_path / "wells.parquet", long_field=True)
    out = tmp_path / "package"
    export.export_package([str(source)], str(out), vector_format="shp")

    assert (out / "data" / "wells.shp").exists()
    index = json.loads((out / "EXPORT.json").read_text(encoding="utf-8"))
    losses = index["layers"][0]["losses"]
    assert "population_density_2020" in losses["field_names_truncated"]
    frame = pyogrio.read_dataframe(out / "data" / "wells.shp")
    assert len(frame) == 4


def test_export_vector_without_crs_is_refused(tmp_path):
    from mapsmith import export

    target = tmp_path / "no_crs.parquet"
    gpd.GeoDataFrame(
        {"name": ["a"]}, geometry=[shapely_point.Point(0, 0)]
    ).to_parquet(target)
    with pytest.raises(ValueError, match="coordinate system|CRS"):
        export.export_package([str(target)], str(tmp_path / "package"))


def test_export_normalizes_local_paths(tmp_path):
    import sys

    from mapsmith.export import normalize_manifest

    record = {
        "spec_version": "1.0.0-draft.12",
        "operation": "buffer_layer",
        "parameters": {},
        "inputs": [{"path": "C:\\Users\\qualcuno\\input.gpkg", "sha256": "a" * 64}],
        "output": {"path": "D:\\Dati\\out.parquet", "sha256": "c" * 64},
        "engine": {"name": "mapsmith", "version": "0.13.1"},
        "verification": [{"name": "result_not_empty", "passed": True, "detail": "1"}],
        "started_at": "2026-12-05T08:00:00Z",
        "finished_at": "2026-12-05T08:00:01Z",
    }
    normalized = normalize_manifest(record)
    text = json.dumps(normalized)
    assert "C:\\" not in text and "qualcuno" not in text and "D:\\Dati" not in text
    assert normalized["x-mapsmith:normalized_paths"] is True
    assert normalized["inputs"][0]["path"] == "input.gpkg"
    assert normalized["output"]["path"] == "out.parquet"
    assert record["inputs"][0]["path"].startswith("C:")  # the original is untouched

    sys.path.insert(0, str(Path(__file__).parent / "data"))
    from manifest_spec_validator import problems

    assert problems(normalized) == []


def test_export_includes_normalized_source_and_derivative_manifests(tmp_path):
    from mapsmith import export
    from mapsmith.provenance import dataset_sha256

    source = _raster(tmp_path / "dem.tif")
    # A source manifest with a local absolute path inside, as any real one has.
    (tmp_path / "dem.tif.provenance.json").write_text(
        json.dumps(
            {
                "spec_version": "1.0.0-draft.12",
                "operation": "slope",
                "parameters": {},
                "inputs": [],
                "output": {"path": str(source), "sha256": dataset_sha256(source)},
                "engine": {"name": "mapsmith", "version": "0.13.1"},
                "verification": [{"name": "result_not_empty", "passed": True, "detail": "1"}],
                "started_at": "2026-12-05T08:00:00Z",
                "finished_at": "2026-12-05T08:00:01Z",
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "package"
    result = export.export_package([str(source)], str(out))

    layer = result["layers"][0]
    assert layer["status"] == "verified"
    source_copy = out / "manifests" / "dem.source.provenance.json"
    assert source_copy.exists()
    assert str(tmp_path) not in source_copy.read_text(encoding="utf-8")
    derivative = (out / "data" / "dem.tif.provenance.json").read_text(encoding="utf-8")
    assert str(tmp_path) not in derivative
    assert json.loads(derivative)["x-mapsmith:normalized_paths"] is True


def test_export_html_is_self_contained_and_offline(tmp_path):
    import re

    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "package"
    result = export.export_package([str(source)], str(out))

    index_html = out / "index.html"
    assert result["index_html"] == str(index_html)
    html = index_html.read_text(encoding="utf-8")
    assert '"layers"' in html and "wells" in html
    assert not re.search(r'(src|href)\s*=\s*"https?://', html)
    # the panel's own intake, fed statically: no MCP host in a saved file
    assert "ui/notifications/tool-result" in html


def test_export_html_shows_failed_verification(tmp_path):
    from mapsmith import export

    source = _raster(tmp_path / "dem.tif")
    (tmp_path / "dem.tif.provenance.json").write_text(
        json.dumps(
            {
                "spec_version": "1.0.0-draft.12",
                "operation": "slope",
                "parameters": {},
                "inputs": [],
                "output": {"path": str(source), "sha256": "c" * 64},
                "engine": {"name": "mapsmith", "version": "0.13.1"},
                "verification": [
                    {
                        "name": "crs_matches",
                        "passed": False,
                        "critical": True,
                        "detail": "expected EPSG:32633, got EPSG:4326",
                    }
                ],
                "started_at": "2026-12-05T08:00:00Z",
                "finished_at": "2026-12-05T08:00:01Z",
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "package"
    export.export_package([str(source)], str(out))

    html = (out / "index.html").read_text(encoding="utf-8")
    assert "crs_matches" in html
    assert "expected EPSG:32633, got EPSG:4326" in html
    assert "failed" in html


def test_export_derivative_manifests_conform_to_the_spec(tmp_path):
    import sys

    from mapsmith import export

    source = _points(tmp_path / "wells.parquet")
    out = tmp_path / "package"
    result = export.export_package([str(source)], str(out))

    sys.path.insert(0, str(Path(__file__).parent / "data"))
    from manifest_spec_validator import problems

    for layer in result["layers"]:
        record = json.loads((out / layer["manifest"]).read_text(encoding="utf-8"))
        assert problems(record) == []
        assert record["operation"] == "export_map_package"




