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
                "x-mapsmith:output_matches_source",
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


def _derivative_manifest(
    source_path: str,
    produced_path: Path,
    notes: dict[str, Any] | None = None,
    converted: bool = False,
    expect_count: int | None = None,
    expect_crs: Any = None,
) -> Path:
    """Every converted copy gets its own record, linked to the source.

    The copy is what the recipient opens: its digest is computed on the bytes
    in the package. A plain copy is verified byte-identical to the source; a
    converted file is verified on what a conversion must keep — the features
    and the CRS — with any declared loss in the record's parameters.
    """
    from . import __version__

    record = ProvenanceRecord(
        operation="export_map_package",
        parameters=notes or {},
        inputs=[InputRecord.from_path(source_path, crs=verify.probe_crs(source_path), argument="source")],
        engine={"name": "mapsmith", "version": __version__},
    )

    if converted:
        # Expectations come from the frame the caller just wrote: pyogrio's
        # read_info on a Parquet source would go through GDAL's Parquet
        # driver, which on some builds wants duckdb.dll and fails with a DLL
        # error instead of reading anything.
        expected = expect_count
        expected_crs = expect_crs if expect_crs is not None else verify.probe_crs(source_path)

        def checks() -> list[verify.Check]:
            return verify.verify_vector_output(
                str(produced_path), expect_crs=expected_crs, expect_count=expected, on_empty="ignore"
            )

    else:

        def checks() -> list[verify.Check]:
            same = dataset_sha256(source_path) == dataset_sha256(produced_path)
            return [
                verify.Check(
                    "x-mapsmith:output_matches_source",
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


def _truncated_field_names(frame: Any) -> dict[str, str]:
    """Deterministic 10-character field names for Shapefile, with the mapping."""
    mapping: dict[str, str] = {}
    used = set(frame.columns)
    for name in frame.columns:
        if name == frame.geometry.name or len(name) <= 10:
            continue
        candidate = name[:10]
        suffix = 0
        while candidate in used or candidate in mapping.values():
            suffix += 1
            candidate = f"{name[:9 - len(str(suffix))]}_{suffix}"
        mapping[name] = candidate
        used.add(candidate)
    return mapping


def _convert_vector(path: str, data_dir: Path, vector_format: str) -> tuple[Path, dict[str, Any], Path]:
    """Convert one vector layer for delivery: (produced file, loss notes, manifest).

    GPKG goes through the same engine as `convert_format` — re-read and
    verified there. FileGDB and Shapefile are export-only paths: the first is
    lossless for our layers, the second declares every truncated field name
    in the package index instead of truncating silently.
    """
    from .engines import vector

    if verify.probe_crs(path) == verify.UNKNOWN_CRS:
        raise ValueError(
            f"cannot export {path!r}: the layer has no declared coordinate system "
            "(CRS). MapSmith does not deliver data whose georeferencing is unknown — "
            "inspect it with describe_dataset and assign the CRS first."
        )
    stem = Path(path).stem
    if vector_format == "gpkg":
        produced = data_dir / f"{stem}.gpkg"
        result = vector.convert(path, str(produced))
        # convert's own manifest stays beside the data file; the package's
        # derivative record names THIS operation, or the conformance sweep
        # would read a convert_format record for an export_map_package call.
        manifest = _derivative_manifest(
            path,
            produced,
            notes={"target_format": "gpkg"},
            converted=True,
            expect_count=result["feature_count"],
            expect_crs=verify.probe_crs(str(produced)),
        )
        return produced, {}, manifest
    if vector_format not in ("filegdb", "shp"):
        raise ValueError(f"vector_format must be gpkg, filegdb or shp, got {vector_format!r}")

    readers.refuse_costly_input(path)
    import pyogrio

    frame = readers.read_vector(path)
    notes: dict[str, Any] = {}
    if vector_format == "filegdb":
        produced = data_dir / f"{stem}.gdb"
        driver = "OpenFileGDB"
    else:
        produced = data_dir / f"{stem}.shp"
        driver = "ESRI Shapefile"
        mapping = _truncated_field_names(frame)
        if mapping:
            notes["field_names_truncated"] = mapping
            frame = frame.rename(columns=mapping)
    pyogrio.write_dataframe(frame, produced, driver=driver, layer=stem)
    manifest = _derivative_manifest(
        path, produced, notes=notes, converted=True, expect_count=len(frame), expect_crs=frame.crs
    )
    return produced, notes, manifest


def normalize_manifest(record: dict[str, Any]) -> dict[str, Any]:
    """A manifest fit for delivery: no local absolute paths.

    The evidence stays (operations, parameters, digests, checks); the paths
    become basenames, because a package must not carry the producing machine's
    layout — and a path with a user name in it is a small personal-data leak.
    The normalization is declared in the record itself. The original manifest
    on disk is never modified.
    """
    import copy

    normalized = copy.deepcopy(record)

    def basename(value: Any) -> Any:
        if not isinstance(value, str) or not value:
            return value
        if "/" not in value and "\\" not in value:
            return value
        return value.replace("\\", "/").rsplit("/", 1)[-1]

    for entry in normalized.get("inputs", []):
        if isinstance(entry, dict) and "path" in entry:
            entry["path"] = basename(entry["path"])
    output = normalized.get("output")
    if isinstance(output, dict) and "path" in output:
        output["path"] = basename(output["path"])
    normalized["x-mapsmith:normalized_paths"] = True
    return normalized


def _proof_sections(proofs: list[dict[str, Any]]) -> str:
    """Static HTML: per-layer status, workflow and every recorded check."""
    import html

    parts = []
    for proof in proofs:
        rows = []
        for check in proof.get("verification", []):
            outcome = (
                "passed"
                if check.get("passed")
                else ("failed" if check.get("critical", True) else "warning")
            )
            rows.append(
                "<tr><td>{}</td><td><strong>{}</strong></td><td>{}</td></tr>".format(
                    html.escape(str(check.get("name", ""))),
                    outcome,
                    html.escape(str(check.get("detail", ""))),
                )
            )
        steps = "".join(f"<li><code>{html.escape(str(s))}</code></li>" for s in proof.get("workflow", []))
        if proof.get("workflow_error"):
            steps = f"<li>workflow not reconstructed: {html.escape(proof['workflow_error'])}</li>"
        parts.append(
            "<details open><summary><strong>{}</strong> — {}</summary>".format(
                html.escape(proof["source"]), html.escape(proof["status"])
            )
            + (f"<h4>Workflow</h4><ol>{steps}</ol>" if steps else "")
            + (
                "<table><tr><th>check</th><th>outcome</th><th>detail</th></tr>"
                + "".join(rows)
                + "</table>"
                if rows
                else "<p>No verification recorded for this layer.</p>"
            )
            + "</details>"
        )
    return (
        "<section id='proof' style='padding:12px 16px;font:13px/1.45 system-ui'>"
        "<h2>Provenance and verification</h2>"
        "<p>Map previews are simplified and capped for display; the full datasets "
        "are in <code>data/</code>, their records in <code>manifests/</code>, and "
        "<code>EXPORT.json</code> indexes hashes, formats and declared losses.</p>"
        + "".join(parts)
        + "</section>"
    )


def build_index_html(payload: dict[str, Any], proofs: list[dict[str, Any]]) -> str:
    """The panel's own HTML, fed statically instead of by an MCP host.

    The handshake is neutralized (no host exists in a saved file) and the
    payload arrives through the panel's own `onToolResult` intake, so the map
    a recipient opens is the same renderer the analyst saw in chat.
    """
    from .ui import MAP_HTML

    embedded = json.dumps(payload).replace("</", "<\\/")
    bootstrap = (
        "<script>\n"
        "try { pending = {}; } catch (e) {}\n"
        "document.body.style.height = 'auto';\n"
        "document.getElementById('app').style.height = '65vh';\n"
        "onToolResult({ structuredContent: " + embedded + " });\n"
        "</script>"
    )
    return MAP_HTML.replace("</body>", _proof_sections(proofs) + "\n" + bootstrap + "\n</body>")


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
        status, original = _original_status(path)
        if path.lower().endswith((".tif", ".tiff")):
            readers.refuse_costly_input(path)
            produced = data_dir / Path(path).name
            info = _copy_raster(path, produced)
            manifest = _derivative_manifest(path, produced)
            kind, fmt, losses = "raster", "geotiff", {}
        else:
            produced, losses, manifest = _convert_vector(path, data_dir, vector_format)
            info = {"sha256": dataset_sha256(produced)}
            kind, fmt = "vector", vector_format
        moved = manifests_dir / f"{produced.stem}.export.provenance.json"
        shutil.move(str(manifest), moved)
        moved.write_text(
            json.dumps(normalize_manifest(json.loads(moved.read_text(encoding="utf-8"))), indent=2)
            + "\n",
            encoding="utf-8",
        )
        entry = {
            "source": Path(path).name,
            "data_file": f"data/{produced.name}",
            "manifest": f"manifests/{moved.name}",
            "kind": kind,
            "format": fmt,
            "status": status,
            "losses": losses,
            **info,
        }
        if original is not None:
            source_copy = manifests_dir / f"{produced.stem}.source.provenance.json"
            source_copy.write_text(
                json.dumps(normalize_manifest(json.loads(original.read_text(encoding="utf-8"))), indent=2)
                + "\n",
                encoding="utf-8",
            )
            entry["source_manifest"] = f"manifests/{source_copy.name}"
        layers.append(entry)

    index = {"format_version": 1, "operation": "export_map_package", "layers": layers}
    export_json = out / "EXPORT.json"
    export_json.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")

    from . import preview

    proofs = []
    for path, entry in zip(paths, layers, strict=True):
        read = entry.get("source_manifest") or entry["manifest"]
        record = json.loads((out / read).read_text(encoding="utf-8"))
        proof = {
            "source": entry["source"],
            "status": entry["status"],
            "verification": record.get("verification") or [],
            "workflow": [],
        }
        try:
            from .lineage import lineage

            walk = lineage(path, scan_root=str(Path(path).parent))
            proof["workflow"] = [step["operation"] for step in walk.get("steps", [])]
        except Exception as exc:  # noqa: BLE001 — the package still ships, with the reason shown
            proof["workflow_error"] = str(exc)
        proofs.append(proof)

    index_html = out / "index.html"
    index_html.write_text(
        build_index_html(preview.map_preview(paths), proofs), encoding="utf-8"
    )
    return {
        "output_dir": str(out),
        "index_html": str(index_html),
        "export_json": str(export_json),
        "output": str(out / layers[0]["data_file"]),
        "provenance": str(out / layers[0]["manifest"]),
        "layers": layers,
        "warnings": [],
    }
