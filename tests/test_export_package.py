"""The export package: a defensible map artifact (design of 2026-12-05)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
rasterio = pytest.importorskip("rasterio")


def _raster(path: Path) -> Path:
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

    manifest = out / "manifests" / "dem.export.provenance.json"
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
    fields = {"nome": ["a", "b", "c", "d"]}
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
        {"nome": ["a"]}, geometry=[shapely_point.Point(0, 0)]
    ).to_parquet(target)
    with pytest.raises(ValueError, match="coordinate system|CRS"):
        export.export_package([str(target)], str(tmp_path / "package"))

