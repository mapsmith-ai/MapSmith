"""SAGA interpolation through a bounded subprocess and MapSmith-owned outputs."""

from __future__ import annotations

import math
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import shapely

from .. import readers, stacks, verify, workspace
from ..errors import DomainImportError, DomainRuntimeError, DomainValueError
from ..provenance import InputRecord, ProvenanceRecord
from . import interpolation

_SAGA_NODATA = -99999.0
_SAGA_SENTINEL_32 = np.float32(_SAGA_NODATA)
_SENTINEL_ROUNDING_LOW = (
    float(np.nextafter(_SAGA_SENTINEL_32, np.float32(-np.inf))) + _SAGA_NODATA
) / 2
_SENTINEL_ROUNDING_HIGH = (
    float(np.nextafter(_SAGA_SENTINEL_32, np.float32(np.inf))) + _SAGA_NODATA
) / 2
_GRID_EPSILON = 1e-9


def _rasterio():
    try:
        import rasterio
    except ImportError as exc:
        raise DomainImportError(
            "natural_neighbour_interpolation requires the raster extra: "
            "pip install mapsmith[raster]"
        ) from exc
    return rasterio


def _environment(executable: str, scratch: Path) -> dict[str, str]:
    inherited = {
        name: os.environ[name]
        for name in (
            "PATH",
            "PATHEXT",
            "COMSPEC",
            "SYSTEMROOT",
            "SystemRoot",
            "WINDIR",
            "SystemDrive",
            "OS",
            "NUMBER_OF_PROCESSORS",
            "GDAL_SKIP",
            "PROJ_NETWORK",
        )
        if name in os.environ
    }
    inherited.update(
        {
            "HOME": str(scratch),
            "USERPROFILE": str(scratch),
            "APPDATA": str(scratch),
            "LOCALAPPDATA": str(scratch),
            "TEMP": str(scratch),
            "TMP": str(scratch),
        }
    )
    command = Path(executable)
    inherited["PATH"] = str(command.parent) + os.pathsep + inherited.get("PATH", "")
    if command.parent.name == "saga" and command.parent.parent.name == "apps":
        root = command.parent.parent.parent
        inherited["PATH"] = (
            str(command.parent) + os.pathsep + str(root / "bin") + os.pathsep + inherited["PATH"]
        )
        inherited["GDAL_DATA"] = str(root / "apps" / "gdal" / "share" / "gdal")
        inherited["GDAL_DRIVER_PATH"] = str(root / "apps" / "gdal" / "lib" / "gdalplugins")
        inherited["PROJ_DATA"] = str(root / "share" / "proj")
    return inherited


def _run_bounded(
    command: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: int,
    record: Any,
    label: str,
) -> subprocess.CompletedProcess:
    for attempt in range(1, 4):
        done = subprocess.run(
            command,
            env=env,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            shell=False,
        )
        if done.returncode != 3221225781:
            break
        if attempt == 3:
            record.notes.append(
                f"{label} failed after 3/3 attempts with Windows native startup "
                "error 0xC0000135"
            )
            return done
    if done.returncode == 0 and attempt > 1:
        record.notes.append(
            f"{label} succeeded on attempt {attempt}/3 after Windows native startup "
            "error 0xC0000135"
        )
    return done


def _version(executable: str, env: dict[str, str], cwd: Path, record: Any) -> str:
    done = _run_bounded(
        [executable, "--version"],
        env=env,
        cwd=cwd,
        timeout=30,
        record=record,
        label="SAGA --version",
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"SAGA --version exited {done.returncode}: {(done.stderr or done.stdout)[-1000:]}"
        )
    text = (done.stdout or done.stderr).strip()
    if not text:
        raise RuntimeError("SAGA --version returned no version")
    return text.splitlines()[0]


def natural_neighbour_interpolation(
    points_path: str,
    output_path: str,
    field_name: str,
    cell_size: float,
) -> dict[str, Any]:
    """Sibson surface from point measurements, with no extrapolation."""
    rasterio = _rasterio()
    from rasterio.transform import from_origin

    interpolation._refuse_sidecars(output_path)
    if isinstance(cell_size, bool) or not (cell_size > 0 and math.isfinite(cell_size)):
        raise DomainValueError(f"cell_size must be positive and finite, got {cell_size}")
    if not field_name or not str(field_name).strip():
        raise DomainValueError("field_name is required: name the attribute to interpolate.")
    layer = readers.read_vector(points_path)
    if layer.crs is None:
        raise DomainValueError(
            readers.no_crs_message(
                layer,
                f"{points_path} declares no CRS, so the natural-neighbour distances "
                "and cell size mean nothing.",
            )
        )
    crs = layer.crs
    if crs.is_geographic:
        raise DomainValueError(
            "natural_neighbour_interpolation on a geographic CRS would compute "
            "neighbours from distances in degrees. Reproject to a projected CRS first."
        )
    if not crs.is_projected:
        raise DomainValueError(
            f"natural_neighbour_interpolation needs a projected CRS, and {points_path} "
            f"is in {verify.crs_label(crs)}, which is neither projected nor geographic."
        )
    operation = "natural_neighbour_interpolation"
    values, _cells = interpolation.sample_values(
        layer, field_name, points_path, cell_size, operation
    )
    geometry = layer.geometry
    coordinates, owner = shapely.get_coordinates(geometry.values, return_index=True)
    distinct, heights = interpolation._distinct_samples(
        coordinates, values[owner], points_path, field_name, operation
    )
    low, high = float(heights.min()), float(heights.max())
    if low <= _SENTINEL_ROUNDING_HIGH and high >= _SENTINEL_ROUNDING_LOW:
        raise DomainValueError(
            f"the range of {field_name!r} can round to SAGA's nodata value -99999 "
            "in float32; a valid interpolated cell could become indistinguishable "
            "from nodata. Transform the values to another range first."
        )

    executable = stacks._saga_cmd()
    if not executable:
        raise DomainRuntimeError(
            "natural_neighbour_interpolation needs SAGA with saga_cmd installed and "
            "discoverable, either on PATH or bundled with QGIS"
        )
    pre = verify.verify_loaded_inputs(operation, points_path=layer)
    record = ProvenanceRecord(
        operation=operation,
        parameters={
            "field_name": field_name,
            "cell_size": cell_size,
            "method": 1,
            "method_name": "Sibson",
            "weight": 0,
            "target_definition": 1,
            "target_template": "internal template",
        },
        inputs=[InputRecord.from_path(points_path, crs=verify.crs_label(crs))],
        engine={"name": "SAGA GIS", "version": "unknown"},
    )
    record.crs_decisions = {
        "analysis_crs": verify.crs_label(crs),
        "reason": "SAGA computes Sibson neighbours in the point layer's projected CRS; "
        "cell size and distances use that CRS's linear unit and no reprojection occurs",
    }
    repeated = len(coordinates) - len(distinct)
    if repeated:
        record.notes.append(
            f"{repeated} point(s) repeat a location already present with the same "
            "value; they add nothing to the interpolation"
        )
    multipart = int((geometry.geom_type == "MultiPoint").sum())
    if multipart:
        record.notes.append(
            f"{multipart} row(s) are MultiPoint: each part inherits the row's value"
        )
    samples = gpd.GeoDataFrame(
        {field_name: heights}, geometry=shapely.points(distinct), crs=crs
    )
    record.notes.append(
        f"{len(layer)} input row(s) were normalized to {len(samples)} distinct point "
        "sample(s) in a temporary GeoPackage for SAGA; the original file and its "
        "digest are unchanged"
    )
    west, south = (float(value) for value in distinct.min(axis=0))
    east, north = (float(value) for value in distinct.max(axis=0))
    columns = max(1, math.ceil((east - west) / cell_size - _GRID_EPSILON))
    rows = max(1, math.ceil((north - south) / cell_size - _GRID_EPSILON))
    transform = from_origin(west, north, cell_size, cell_size)
    margin = 1e-6 * max(1.0, abs(low), abs(high))
    counts: dict[str, int] = {}
    root = workspace.root()
    with tempfile.TemporaryDirectory(
        prefix="mapsmith-saga-", dir=str(root) if root else None
    ) as workdir:
        area = Path(workdir)
        source = area / "samples.gpkg"
        template = area / "template.sdat"
        interpolated = area / "interpolated.sdat"
        env = _environment(executable, area)
        with verify.audit_on_failure(record, output_path, pre):
            samples.to_file(source, driver="GPKG", layer="samples")
            with rasterio.open(
                template,
                "w",
                driver="SAGA",
                height=rows,
                width=columns,
                count=1,
                dtype="float32",
                crs=crs.to_wkt(),
                transform=transform,
                nodata=_SAGA_NODATA,
            ) as target:
                target.write(np.full((rows, columns), _SAGA_NODATA, dtype="float32"), 1)
            record.engine = {
                "name": "SAGA GIS",
                "version": _version(executable, env, area, record),
            }
            command = [
                executable,
                "grid_gridding",
                "3",
                "-POINTS",
                str(source),
                "-FIELD",
                field_name,
                "-TARGET_DEFINITION",
                "1",
                "-TARGET_TEMPLATE",
                str(template),
                "-TARGET_OUT_GRID",
                str(interpolated),
                "-METHOD",
                "1",
                "-WEIGHT",
                "0",
            ]
            done = _run_bounded(
                command,
                env=env,
                cwd=area,
                timeout=900,
                record=record,
                label="SAGA grid_gridding",
            )
            if done.returncode != 0:
                raise RuntimeError(
                    f"SAGA exited {done.returncode}: {(done.stderr or done.stdout)[-1000:]}"
                )
            if not interpolated.is_file():
                raise RuntimeError("SAGA returned success without the expected output raster")
            with rasterio.Env(GDAL_PAM_ENABLED="NO"), rasterio.open(interpolated) as produced:
                produced_crs = produced.crs
                produced_shape = (produced.height, produced.width)
                produced_transform = produced.transform
                band = produced.read(1, masked=True)
            if produced_shape != (rows, columns) or produced_transform != transform:
                raise RuntimeError(
                    "SAGA changed the requested grid: expected "
                    f"{(rows, columns)} at {tuple(transform)[:6]}, got "
                    f"{produced_shape} at {tuple(produced_transform)[:6]}"
                )
            if produced_crs is not None and not verify.same_crs(produced_crs, crs):
                raise RuntimeError(
                    "SAGA changed the coordinate system instead of interpolating in the "
                    f"point CRS: expected {verify.crs_label(crs)}, got "
                    f"{verify.crs_label(produced_crs)}"
                )
            if produced_crs is None:
                record.notes.append("SAGA returned no CRS; the point CRS was restored")
            surface = band.astype("float64").filled(np.nan)
            with rasterio.open(
                output_path,
                "w",
                driver="GTiff",
                height=rows,
                width=columns,
                count=1,
                dtype="float64",
                crs=crs.to_wkt(),
                transform=transform,
                nodata=float("nan"),
            ) as target:
                target.write(surface, 1)
        record.notes.append(
            "SAGA float32 output with nodata -99999 was converted losslessly to "
            "float64 GeoTIFF with NaN nodata"
        )

    def checks() -> list[verify.Check]:
        with rasterio.Env(GDAL_PAM_ENABLED="NO"), rasterio.open(output_path) as written:
            found_crs = written.crs
            shape = (written.height, written.width)
            found_transform = written.transform
            final = written.read(1, masked=True)
        valid = np.ma.compressed(final)
        valid = valid[~np.isnan(valid)]
        counts["valid"], counts["total"] = int(valid.size), int(final.size)
        label = verify.crs_label(found_crs) if found_crs is not None else "output has no CRS"
        found = [
            verify.Check("crs_present", found_crs is not None, label),
            verify.Check(
                "crs_matches",
                found_crs is not None and verify.same_crs(found_crs, crs),
                f"expected {verify.crs_label(crs)}, got {label}",
            ),
            verify.Check(
                "shape_preserved",
                shape == (rows, columns) and found_transform == transform,
                f"expected {(rows, columns)} at {tuple(transform)[:6]}, got "
                f"{shape} at {tuple(found_transform)[:6]}",
            ),
            verify.Check(
                "result_not_empty",
                valid.size > 0,
                f"{valid.size}/{final.size} valid cells",
                hint="no cell centre lies inside the points' convex hull; check "
                "the point distribution and cell size",
            ),
        ]
        if valid.size:
            vmin, vmax = float(valid.min()), float(valid.max())
            found.append(
                verify.Check(
                    "values_in_expected_range",
                    low - margin <= vmin and vmax <= high + margin,
                    f"valid cells in [{vmin:.4g}, {vmax:.4g}], expected "
                    f"[{low:.4g}, {high:.4g}]: the range of the samples",
                )
            )
        return found

    manifest, extras = verify.audited(
        record,
        output_path,
        operation=operation,
        preconditions=pre,
        checks_fn=checks,
        repair=False,
    )
    return {
        "output": str(output_path),
        "field_name": field_name,
        "cell_size": cell_size,
        "shape": [rows, columns],
        "valid_cells": counts["valid"],
        "total_cells": counts["total"],
        "engine_used": "saga",
        "provenance": manifest,
        "verified": True,
        **extras,
    }
