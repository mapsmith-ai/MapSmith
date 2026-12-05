"""The export package: a defensible map artifact (design of 2026-12-05).

One command turns MapSmith outputs into a package a third party can open:
GIS data in interoperable formats, the manifests as the proof, an offline
HTML map, and EXPORT.json as the index with hashes and per-layer status.
The dataset of record is never touched: the package holds copies, and every
copy gets its own derivative manifest linked to the source.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from . import readers, verify
from .provenance import InputRecord, ProvenanceRecord, dataset_sha256


def _copy_raster(path: str, dest: Path) -> dict[str, Any]:
    """Copy a GeoTIFF byte-identically and report the copy's digest."""
    shutil.copyfile(path, dest)
    return {"sha256": dataset_sha256(dest)}


def _original_status(path: str) -> tuple[str, Path | None]:
    """The source's proof status: verified / failed / no_provenance.

    A failed critical check in the source's manifest marks the layer failed;
    a manifest with no verification entries cannot vouch for anything either.
    """
    manifest = Path(f"{path}.provenance.json")
    if not manifest.exists():
        return "no_provenance", None
    record = json.loads(manifest.read_text(encoding="utf-8"))
    checks = record.get("verification") or []
    if any(not c.get("passed", True) and c.get("critical", True) for c in checks):
        return "failed", manifest
    if not checks:
        return "no_provenance", manifest
    return "verified", manifest


def _derivative_manifest(
    source_path: str, produced_path: Path, notes: dict[str, Any] | None = None
) -> Path:
    """Every converted copy gets its own record, linked to the source.

    The copy is what the recipient opens: its digest is computed on the bytes
    in the package, and the verification check is the one fact a copy must
    carry — that it matches the source it claims to come from (or, for a
    converted file, that it kept the features and the CRS; the caller writes
    that check).
    """
    from . import __version__

    record = ProvenanceRecord(
        operation="export_map_package",
        parameters=notes or {},
        inputs=[InputRecord.from_path(source_path, crs=verify.probe_crs(source_path), argument="source")],
        engine={"name": "mapsmith", "version": __version__},
    )

    def checks() -> list[verify.Check]:
        same = dataset_sha256(source_path) == dataset_sha256(produced_path)
        return [
            verify.Check(
                "output_matches_source",
                same,
                "the copy is byte-identical to the source" if same else "the copy differs from the source",
                observed=dataset_sha256(produced_path),
                expected=dataset_sha256(source_path),
            )
        ]

    manifest, _ = verify.audited(
        record, str(produced_path), operation="export_map_package", checks_fn=checks, repair=False
    )
    return Path(manifest)


def export_package(
    paths: list[str], output_dir: str, vector_format: str = "gpkg"
) -> dict[str, Any]:
    """Package datasets as a defensible map artifact (see module docstring)."""
    if not paths:
        raise ValueError("pass at least one dataset path to export")
    out = Path(output_dir)
    data_dir = out / "data"
    manifests_dir = out / "manifests"
    data_dir.mkdir(parents=True, exist_ok=True)
    manifests_dir.mkdir(parents=True, exist_ok=True)

    layers = []
    for path in paths:
        if not path.lower().endswith((".tif", ".tiff")):
            raise ValueError(
                f"cannot export {path!r} yet: this increment copies GeoTIFF rasters; "
                "vector export (GPKG, FileGDB, Shapefile) is the next task"
            )
        readers.refuse_costly_input(path)
        produced = data_dir / Path(path).name
        status, _original = _original_status(path)
        info = _copy_raster(path, produced)
        manifest = _derivative_manifest(path, produced)
        moved = manifests_dir / f"{produced.stem}.export.provenance.json"
        shutil.move(str(manifest), moved)
        layers.append(
            {
                "source": Path(path).name,
                "data_file": f"data/{produced.name}",
                "manifest": f"manifests/{moved.name}",
                "kind": "raster",
                "format": "geotiff",
                "status": status,
                **info,
            }
        )

    index = {"format_version": 1, "operation": "export_map_package", "layers": layers}
    export_json = out / "EXPORT.json"
    export_json.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    return {
        "output_dir": str(out),
        "index_html": None,
        "export_json": str(export_json),
        "layers": layers,
        "warnings": [],
    }
