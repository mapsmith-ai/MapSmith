"""The export package: a defensible map artifact (design of 2026-12-05).

One command turns MapSmith outputs into a package a third party can open:
GIS data in interoperable formats, the manifests as the proof, an offline
HTML map, and EXPORT.json as the index with hashes and per-layer status.

Rules the reviews of 2026-12-05 made load-bearing:

- The dataset of record is never touched. The output directory must be new
  or empty, no two inputs may land on the same name, and no destination may
  coincide with an input — checked before anything is written.
- A layer is "verified" only when a critical check passed AND the manifest's
  recorded digest matches the bytes as they are now. Missing proof is
  "no_provenance", no critical checks is "unchecked", a digest that no longer
  matches is "stale_provenance" — never a green tick on hope.
- Nothing local survives in the package: paths become basenames in the
  manifests, in the preview payload, and inside free-text fields that quote
  them (SQL text, parameters, notes, check details).
- The HTML is offline by construction: a CSP that forbids the network, and
  the panel's static mode, which skips both the host handshake and the
  basemap probe.
- Every write is audited: a failed write leaves a manifest saying so.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

from . import preview, readers, verify
from .errors import DomainValueError
from .provenance import InputRecord, ProvenanceRecord, dataset_sha256, read_provenance

_OTHER_RASTER_EXTENSIONS = (".img", ".asc", ".nc", ".vrt", ".jp2", ".png", ".jpg", ".jpeg")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024  # same ceiling as lineage.py


def _classify(record: dict[str, Any]) -> str:
    """The preview panel's three states, shared so the two surfaces agree.

    "All critical checks passed" is vacuously true when no critical check ran
    (run_sql's only check is non-critical), so an empty critical set is
    "unchecked", never "verified". A missing `passed` property is not a pass.
    """
    checks = record.get("verification")
    if not isinstance(checks, list):
        checks = []
    critical = [c for c in checks if c.get("critical", True)]
    if any(c.get("passed") is not True for c in critical):
        return "failed"
    return "verified" if critical else "unchecked"


def _original_status(path: str) -> tuple[str, dict[str, Any] | None]:
    """The source's proof status, bound to the bytes as they are now.

    A manifest that records another digest describes another dataset: the
    layer is "stale_provenance", and saying so is the entire difference
    between carrying evidence and carrying a claim.
    """
    try:
        if Path(f"{path}.provenance.json").stat().st_size > _MAX_MANIFEST_BYTES:
            return "no_provenance", None
        record = read_provenance(path)
    except (OSError, ValueError, json.JSONDecodeError):
        return "no_provenance", None
    status = _classify(record)
    if status == "verified":
        digest = (record.get("output") or {}).get("sha256")
        if not digest or digest != dataset_sha256(path):
            return "stale_provenance", record
    return status, record


def normalize_manifest(record: dict[str, Any], *, local_paths: tuple[str, ...] = ()) -> dict[str, Any]:
    """A manifest fit for delivery: no local absolute paths, no path quoting.

    Path fields become basenames; the containers that can QUOTE a local path
    (parameters with input lists or SQL text, notes, crs_decisions,
    environment, check details) get every known local path replaced by its
    basename — targeted substitution of the paths this run actually used,
    never an indiscriminate rewrite of arbitrary strings. The digests, the
    parameters and the checks are otherwise verbatim, and the record says
    the normalization happened. The original manifest is not modified.
    """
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

    replacements: list[tuple[str, str]] = []
    for local in local_paths:
        base = basename(local)
        for variant in {local, local.replace("\\", "/")}:
            if variant != base:
                replacements.append((variant, base))

    def scrub(value: Any) -> Any:
        if isinstance(value, str):
            for original, base in replacements:
                value = value.replace(original, base)
            return value
        if isinstance(value, list):
            return [scrub(v) for v in value]
        if isinstance(value, dict):
            return {k: scrub(v) for k, v in value.items()}
        return value

    parameters = normalized.get("parameters")
    if isinstance(parameters, dict):
        for key, value in parameters.items():
            if key in ("input_paths", "paths") and isinstance(value, list):
                parameters[key] = [basename(v) for v in value]
            elif key.endswith("_path") and isinstance(value, str):
                parameters[key] = basename(value)
    for container in ("parameters", "notes", "crs_decisions", "environment"):
        if container in normalized:
            normalized[container] = scrub(normalized[container])
    for check in normalized.get("verification", []):
        if isinstance(check, dict):
            for key in ("detail", "hint", "observed", "expected"):
                if key in check:
                    check[key] = scrub(check[key])
    normalized["x-mapsmith:normalized_paths"] = True
    return normalized


def _new_record(source_path: str, notes: dict[str, Any]) -> ProvenanceRecord:
    from . import __version__

    return ProvenanceRecord(
        operation="export_map_package",
        parameters=notes or {},
        inputs=[
            InputRecord.from_path(source_path, crs=verify.probe_crs(source_path), argument="source")
        ],
        engine={"name": "mapsmith", "version": __version__},
    )


def _write_vector_with_driver(frame: Any, produced: Path, driver: str, layer: str) -> None:
    """The one pyogrio write, a named seam for fault-injection tests."""
    import pyogrio

    pyogrio.write_dataframe(frame, produced, driver=driver, layer=layer)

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


def _measure_conversion_losses(frame: Any, produced: Path, mapping: dict[str, str]) -> dict[str, Any]:
    """Re-read the converted file and declare what the format changed.

    Dtype coercions are declared per field. Values are a different matter:
    an integer that Float64 cannot represent exactly comes back as ANOTHER
    number (measured on OpenFileGDB with 2**53 and 2**53 + 1), and that is
    refused, not declared — a delivery that changes a measurement is not a
    delivery, whatever the index says.
    """
    reread = readers.read_vector(str(produced))
    coercions: dict[str, str] = {}
    for column in frame.columns:
        if column == frame.geometry.name:
            continue
        target = mapping.get(column, column)
        if target not in reread.columns:
            coercions[column] = "the field did not survive the write"
            continue
        source_dtype = str(frame[column].dtype)
        dest_dtype = str(reread[target].dtype)
        if source_dtype != dest_dtype:
            coercions[column] = f"{source_dtype} -> {dest_dtype}"
        if source_dtype.startswith(("int", "Int")) and dest_dtype.startswith(("float", "Float")):
            for value in frame[column].dropna():
                if int(float(value)) != int(value):
                    raise DomainValueError(
                        f"the field {column!r} holds the integer {value}, which this "
                        f"writer stores as Float64 and reads back as {float(value)!r} — "
                        "a silent numeric change, not a declared loss. Refused: export "
                        "as GPKG (integer-safe), or cast the field yourself first."
                    )
    return {"dtype_coercions": coercions} if coercions else {}


def _preflight(paths: list[str], output_dir: str, vector_format: str) -> None:
    """Everything that could overwrite or collide, refused before any write."""
    if not paths:
        raise DomainValueError("pass at least one dataset path to export")
    out = Path(output_dir)
    # Re-exporting into an existing package is legitimate (the previous one is
    # this tool's own output), but a linked directory is not: the writes would
    # land wherever the link points. Checked before anything is written.
    from .provenance import _is_link

    for candidate in (out, out / "data", out / "manifests"):
        if _is_link(candidate):
            raise DomainValueError(
                f"{candidate} is a symlink or a junction: an export writes only "
                "into real directories, never through a link to somewhere else."
            )
    resolved_out = out.resolve()
    seen: dict[str, str] = {}
    for path in paths:
        source = Path(path).resolve()
        if source == resolved_out or resolved_out in source.parents:
            raise DomainValueError(
                f"the input {path!r} sits inside the package directory: exporting "
                "it there could rewrite the input itself. Choose another output_dir."
            )
        if source.is_dir() and source in resolved_out.parents:
            raise DomainValueError(
                f"the output directory is inside the input container {path!r}; refused."
            )
        lower = path.lower()
        if lower.endswith((".tif", ".tiff")):
            name = Path(path).name
        elif lower.endswith(_OTHER_RASTER_EXTENSIONS):
            raise DomainValueError(
                f"cannot export {path!r}: this increment copies GeoTIFF rasters "
                "(.tif). Convert the raster to GeoTIFF first, then export it."
            )
        else:
            extension = {"gpkg": ".gpkg", "filegdb": ".gdb", "shp": ".shp"}.get(vector_format)
            if extension is None:
                raise DomainValueError(f"vector_format must be gpkg, filegdb or shp, got {vector_format!r}")
            name = f"{Path(path).stem}{extension}"
        if name in seen:
            raise DomainValueError(
                f"two inputs would be written under the same name {name!r} "
                f"({seen[name]!r} and {path!r}): the second would overwrite the "
                "first and the index would describe bytes that are no longer "
                "there. Rename one input, or export them as two packages."
            )
        seen[name] = path


def _proof_sections(proofs: list[dict[str, Any]]) -> str:
    """Static HTML: per-layer status, workflow, checks, and the full records."""
    import html

    parts = []
    for proof in proofs:
        rows = []
        for check in proof.get("verification", []):
            outcome = (
                "passed"
                if check.get("passed") is True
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
        records = "".join(
            f"<details><summary>{html.escape(label)}</summary><pre style='white-space:pre-wrap;word-break:break-all'>"
            f"{html.escape(json.dumps(record, indent=2))}</pre></details>"
            for label, record in proof.get("records", [])
        )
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
            + records
            + "</details>"
        )
    return (
        "<section id='proof' style='padding:12px 16px;font:13px/1.45 system-ui'>"
        "<h2>Provenance and verification</h2>"
        "<p>Map previews are simplified and capped for display; the full datasets "
        "are in <code>data/</code> with their derivative records beside them, the "
        "source records in <code>manifests/</code>, and <code>EXPORT.json</code> "
        "indexes hashes, formats and declared losses.</p>"
        + "".join(parts)
        + "</section>"
    )


def build_index_html(payload: dict[str, Any], proofs: list[dict[str, Any]]) -> str:
    """The panel's own HTML, in static mode and behind a no-network CSP.

    `__MAPSMITH_STATIC__` skips both the host handshake and the basemap probe
    in `ui.py`; the CSP forbids the network outright, so a saved file cannot
    tell a tile server where the recipient is looking. The payload arrives
    through the panel's own `onToolResult` intake — same renderer as in chat.
    """
    from .ui import MAP_HTML

    embedded = json.dumps(payload)
    # An HTML script end tag is case-insensitive: escaping only "</" would
    # leave "</ScRiPt>" working. Escape the character, whatever the case.
    embedded = embedded.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    bootstrap = (
        "<script>\n"
        "document.body.style.height = 'auto';\n"
        "document.getElementById('app').style.height = '65vh';\n"
        "onToolResult({ structuredContent: " + embedded + " });\n"
        "</script>"
    )
    with_static = MAP_HTML.replace(
        '"use strict";', 'window.__MAPSMITH_STATIC__ = true;\n"use strict";', 1
    )
    with_csp = with_static.replace(
        "<head>",
        "<head>\n<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; "
        "img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'\">",
        1,
    )
    return with_csp.replace("</body>", _proof_sections(proofs) + "\n" + bootstrap + "\n</body>")


def export_package(
    paths: list[str], output_dir: str, vector_format: str = "gpkg"
) -> dict[str, Any]:
    """Package datasets as a defensible map artifact (see module docstring)."""
    _preflight(paths, output_dir, vector_format)
    out = Path(output_dir)
    data_dir = out / "data"
    manifests_dir = out / "manifests"
    data_dir.mkdir(parents=True, exist_ok=True)
    manifests_dir.mkdir(parents=True, exist_ok=True)

    layers = []
    extras_warnings: list[str] = []
    for path in paths:
        status, source_record = _original_status(path)
        losses: dict[str, Any] = {}
        if path.lower().endswith((".tif", ".tiff")):
            produced = data_dir / Path(path).name
            record = _new_record(path, {"target_format": "geotiff", "copy": "byte-identical"})
            with verify.audit_on_failure(record, str(produced), []):
                shutil.copyfile(path, produced)
            kind, fmt = "raster", "geotiff"

            def checks_fn(path: str = path, produced: Path = produced) -> list[verify.Check]:
                same = dataset_sha256(path) == dataset_sha256(produced)
                return [
                    verify.Check(
                        "x-mapsmith:output_matches_source",
                        same,
                        "the copy is byte-identical to the source"
                        if same
                        else "the copy differs from the source",
                        observed=dataset_sha256(produced),
                        expected=dataset_sha256(path),
                    )
                ]

        else:
            from .engines import vector

            if verify.probe_crs(path) == verify.UNKNOWN_CRS:
                raise DomainValueError(
                    f"cannot export {path!r}: the layer has no declared coordinate "
                    "system (CRS). MapSmith does not deliver data whose "
                    "georeferencing is unknown — inspect it with describe_dataset "
                    "and assign the CRS first."
                )
            stem = Path(path).stem
            kind, fmt = "vector", vector_format
            mapping: dict[str, str] = {}
            if vector_format == "gpkg":
                produced = data_dir / f"{stem}.gpkg"
                result = vector.convert(path, str(produced))
                # The conversion's own evidence is preserved under its own
                # name: the derivative record must not overwrite it, or the
                # repairs and the CRS decision of the conversion are lost.
                convert_manifest = Path(result["provenance"])
                convert_record = json.loads(convert_manifest.read_text(encoding="utf-8"))
                kept = data_dir / f"{stem}.convert.provenance.json"
                shutil.move(str(convert_manifest), kept)
                # Also the preserved conversion record is delivered only in
                # normalized form: it quotes the same local paths.
                kept.write_text(
                    json.dumps(normalize_manifest(convert_record, local_paths=tuple(paths)), indent=2)
                    + "\n",
                    encoding="utf-8",
                )
                record = _new_record(path, {"target_format": "gpkg"})
                # The conversion's CRS decision is carried over with its keys
                # written literally: a dynamic dict copy would be invisible to
                # the crs_decisions sweep.
                convert_decisions = convert_record.get("crs_decisions") or {}
                if "analysis_crs" in convert_decisions:
                    record.crs_decisions["analysis_crs"] = convert_decisions["analysis_crs"]
                if "reason" in convert_decisions:
                    record.crs_decisions["reason"] = convert_decisions["reason"]
                if convert_record.get("repairs"):
                    record.repairs = convert_record["repairs"]
                expect_count = result["feature_count"]
                # The expectation is the SOURCE's CRS, never the output's own.
                expect_crs = verify.probe_crs(path)
            else:
                produced = data_dir / f"{stem}.{'gdb' if vector_format == 'filegdb' else 'shp'}"
                driver = "OpenFileGDB" if vector_format == "filegdb" else "ESRI Shapefile"
                readers.refuse_costly_input(path)
                frame = readers.read_vector(path)
                mapping = _truncated_field_names(frame) if vector_format == "shp" else {}
                notes: dict[str, Any] = {"target_format": vector_format}
                if mapping:
                    notes["field_names_truncated"] = mapping
                    frame = frame.rename(columns=mapping)
                record = _new_record(path, notes)
                record.crs_decisions = {
                    "analysis_crs": verify.crs_label(frame.crs),
                    "reason": "format export only: coordinates and the declared CRS are unchanged",
                }
                with verify.audit_on_failure(record, str(produced), []):
                    _write_vector_with_driver(frame, produced, driver, layer=stem)
                    losses = _measure_conversion_losses(
                        readers.read_vector(path), produced, mapping
                    )
                expect_count = len(frame)
                expect_crs = frame.crs
            if mapping:
                losses["field_names_truncated"] = mapping

            def checks_fn(
                produced: Path = produced, expect_crs: Any = expect_crs, expect_count: int = expect_count
            ) -> list[verify.Check]:
                return verify.verify_vector_output(
                    str(produced), expect_crs=expect_crs, expect_count=expect_count, on_empty="ignore"
                )

        manifest, extras = verify.audited(
            record, str(produced), operation="export_map_package", checks_fn=checks_fn, repair=False
        )
        extras_warnings.extend(extras.get("warnings") or [])
        # The derivative record stays BESIDE the data, under the standard
        # sidecar name: a resolver that opens the package finds it there.
        # Normalized in place, as every other manifest in the package.
        sidecar = Path(manifest)
        sidecar.write_text(
            json.dumps(normalize_manifest(json.loads(sidecar.read_text(encoding="utf-8")), local_paths=tuple(paths)), indent=2)
            + "\n",
            encoding="utf-8",
        )
        entry = {
            "source": Path(path).name,
            "data_file": f"data/{produced.name}",
            "manifest": f"data/{sidecar.name}",
            "kind": kind,
            "format": fmt,
            "status": status,
            "losses": losses,
            "sha256": dataset_sha256(produced),
        }
        if vector_format == "gpkg" and kind == "vector":
            entry["convert_manifest"] = f"data/{produced.stem}.convert.provenance.json"
        if source_record is not None:
            source_copy = manifests_dir / f"{produced.stem}.source.provenance.json"
            source_copy.write_text(
                json.dumps(normalize_manifest(source_record, local_paths=tuple(paths)), indent=2)
                + "\n",
                encoding="utf-8",
            )
            entry["source_manifest"] = f"manifests/{source_copy.name}"
        layers.append(entry)

    index = {"format_version": 1, "operation": "export_map_package", "layers": layers}
    export_json = out / "EXPORT.json"
    export_json.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")

    # Previews are a courtesy, never a reason to lose data and proofs: a layer
    # that cannot be previewed gets a warning, and the package still ships.
    payloads = []
    for path in paths:
        try:
            payloads.append(preview.map_preview([path]))
        except Exception as exc:  # noqa: BLE001 — the exception is the warning's text
            extras_warnings.append(f"preview unavailable for {Path(path).name}: {exc}")
    merged_layers = [layer for p in payloads for layer in p["layers"]]
    for layer in merged_layers:
        if "path" in layer:
            layer["path"] = Path(str(layer["path"])).name
    bounds = [b for p in payloads for b in [p["bounds"]]]
    if bounds:
        payload_bounds = [
            min(b[0] for b in bounds),
            min(b[1] for b in bounds),
            max(b[2] for b in bounds),
            max(b[3] for b in bounds),
        ]
    else:
        payload_bounds = [0.0, 0.0, 0.0, 0.0]
    payload = {"layers": merged_layers, "bounds": payload_bounds, "crs": "EPSG:4326"}

    proofs = []
    for path, entry in zip(paths, layers, strict=True):
        record = json.loads((out / entry["manifest"]).read_text(encoding="utf-8"))
        records = [("derivative manifest (this package)", record)]
        if entry.get("source_manifest"):
            records.append(
                (
                    "source manifest (normalized)",
                    json.loads((out / entry["source_manifest"]).read_text(encoding="utf-8")),
                )
            )
        verification = record.get("verification") or []
        if entry.get("source_manifest"):
            verification = json.loads(
                (out / entry["source_manifest"]).read_text(encoding="utf-8")
            ).get("verification") or verification
        proof = {
            "source": entry["source"],
            "status": entry["status"],
            "verification": verification,
            "workflow": [],
            "records": records,
        }
        try:
            from .lineage import lineage

            walk = lineage(path, scan_root=str(Path(path).parent))
            proof["workflow"] = [step["operation"] for step in walk.get("steps", [])]
        except Exception as exc:  # noqa: BLE001 — the package still ships, with the reason shown
            message = str(exc)
            for path_variant in paths:
                message = message.replace(path_variant, Path(path_variant).name)
            proof["workflow_error"] = message
        proofs.append(proof)

    index_html = out / "index.html"
    index_html.write_text(build_index_html(payload, proofs), encoding="utf-8")
    return {
        "output_dir": str(out),
        "index_html": str(index_html),
        "export_json": str(export_json),
        "output": str(out / layers[0]["data_file"]),
        "provenance": str(out / layers[0]["manifest"]),
        "layers": layers,
        "warnings": extras_warnings,
    }
