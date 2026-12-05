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
