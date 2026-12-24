from __future__ import annotations

import importlib
import json
import pathlib
import subprocess

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import MultiPoint, Point

from mapsmith import catalog, stacks, verify
from mapsmith.engines import dispatch
from mapsmith.plans import Plan, execute, validate


def test_saga_discovery_prefers_path(monkeypatch):
    monkeypatch.setattr(
        stacks.shutil,
        "which",
        lambda name: "C:/custom/saga_cmd.exe" if name == "saga_cmd" else None,
    )
    monkeypatch.setattr(
        pathlib.Path,
        "glob",
        lambda *_args: (_ for _ in ()).throw(AssertionError("QGIS fallback was used")),
    )
    assert stacks._saga_cmd() == "C:/custom/saga_cmd.exe"


def test_saga_discovery_finds_qgis_bundle(monkeypatch, tmp_path):
    root = tmp_path / "QGIS 4.2.3"
    executable = root / "apps" / "saga" / "saga_cmd.exe"
    executable.parent.mkdir(parents=True)
    executable.write_text("", encoding="utf-8")
    monkeypatch.setattr(stacks.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        pathlib.Path,
        "glob",
        lambda self, pattern: iter([root]) if pattern == "QGIS *" else iter([]),
    )
    assert stacks._saga_cmd() == str(executable)


def test_saga_discovery_returns_none_when_absent(monkeypatch):
    monkeypatch.setattr(stacks.shutil, "which", lambda _name: None)
    monkeypatch.setattr(pathlib.Path, "glob", lambda *_args: iter([]))
    assert stacks._saga_cmd() is None


def test_saga_availability_is_a_cheap_path_probe(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("availability must not launch SAGA")
        ),
    )
    for present in (None, "C:/saga/saga_cmd.exe"):
        monkeypatch.setattr(stacks, "_saga_cmd", lambda current=present: current)
        dispatch.available_engines.cache_clear()
        try:
            assert dispatch.available_engines()["saga"] is bool(present)
        finally:
            dispatch.available_engines.cache_clear()


_SQUARE = [(0, 0), (100, 0), (0, 100), (100, 100)]


def _saga_module():
    return importlib.import_module("mapsmith.engines.saga")


def _points(tmp_path, values, locations=_SQUARE, *, crs="EPSG:32632", field="v", name="points"):
    path = tmp_path / f"{name}.parquet"
    gpd.GeoDataFrame(
        {field: values}, geometry=[Point(*xy) for xy in locations], crs=crs
    ).to_parquet(path)
    return str(path)


def _forbid_saga(monkeypatch, tmp_path):
    saga = _saga_module()
    monkeypatch.setattr(
        saga.stacks,
        "_saga_cmd",
        lambda: str(tmp_path / "QGIS 4.2.3/apps/saga/saga_cmd.exe"),
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("SAGA was invoked for an invalid input")

    monkeypatch.setattr(saga.subprocess, "run", forbidden)
    return saga


def _write_fake_sdat(path, template, value):
    rasterio = pytest.importorskip("rasterio")
    with rasterio.open(template) as source:
        profile = source.profile.copy()
        shape = (source.height, source.width)
    profile.update(driver="SAGA", dtype="float32", nodata=-99999.0)
    data = np.full(shape, value, dtype="float32")
    with rasterio.open(path, "w", **profile) as target:
        target.write(data, 1)


def _fake_saga(
    monkeypatch,
    tmp_path,
    *,
    value=7.0,
    returncode=0,
    create_output=True,
    startup_failures=0,
    failing_phase="version",
    source_frames=None,
):
    saga = _saga_module()
    executable = tmp_path / "QGIS 4.2.3/apps/saga/saga_cmd.exe"
    monkeypatch.setattr(saga.stacks, "_saga_cmd", lambda: str(executable))
    calls = []
    remaining = [startup_failures]

    def fake(command, **kwargs):
        calls.append((command, kwargs))
        phase = "version" if "--version" in command else "grid"
        if phase == failing_phase and remaining[0] > 0:
            remaining[0] -= 1
            return subprocess.CompletedProcess(
                command, 3221225781, stdout="", stderr="native startup failure"
            )
        if "--version" in command:
            return subprocess.CompletedProcess(
                command, 0, stdout="SAGA Version: 9.12.4 (64 bit)\n", stderr=""
            )
        if source_frames is not None:
            source = command[command.index("-POINTS") + 1]
            source_frames.append(gpd.read_file(source))
        if create_output:
            output = command[command.index("-TARGET_OUT_GRID") + 1]
            template = command[command.index("-TARGET_TEMPLATE") + 1]
            _write_fake_sdat(output, template, value)
        return subprocess.CompletedProcess(
            command, returncode, stdout="", stderr="simulated SAGA failure"
        )

    monkeypatch.setattr(saga.subprocess, "run", fake)
    return calls


@pytest.mark.parametrize(
    ("values", "asked", "expected"),
    [
        ([1.0, 2.0, 3.0, 4.0], "", "field_name is required"),
        ([1.0, 2.0, 3.0, 4.0], "missing", "is not present"),
        (["1", "2", "3", "4"], "v", "not a number"),
        ([True, False, True, False], "v", "not a number"),
        ([1.0, None, 3.0, 4.0], "v", "no finite value"),
        ([1.0, np.inf, 3.0, 4.0], "v", "no finite value"),
    ],
)
def test_invalid_fields_are_refused_before_saga(values, asked, expected, monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    source = _points(tmp_path, values)
    with pytest.raises(ValueError, match=expected):
        saga.natural_neighbour_interpolation(
            source, str(tmp_path / "out.tif"), asked, 10.0
        )


@pytest.mark.parametrize("cell_size", [0.0, -5.0, float("nan"), float("inf"), True])
def test_invalid_cell_sizes_are_refused_before_saga(cell_size, monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    with pytest.raises(ValueError, match="cell_size must be positive and finite"):
        saga.natural_neighbour_interpolation(
            source, str(tmp_path / "out.tif"), "v", cell_size
        )


@pytest.mark.parametrize(
    ("crs", "expected"),
    [(None, "CRS"), ("EPSG:4326", "geographic CRS"), ("EPSG:4978", "projected CRS")],
)
def test_invalid_crs_is_refused_before_saga(crs, expected, monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0], crs=crs)
    with pytest.raises(ValueError, match=expected):
        saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0)


@pytest.mark.parametrize("kind", ["null", "empty", "polygon"])
def test_non_point_rows_are_refused_before_saga(kind, monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    geometries = [Point(0, 0), Point(100, 0), Point(0, 100), Point(100, 100)]
    geometries[1] = {"null": None, "empty": Point(), "polygon": Point(0, 0).buffer(1)}[kind]
    path = tmp_path / "invalid.parquet"
    gpd.GeoDataFrame({"v": [1.0, 2.0, 3.0, 4.0]}, geometry=geometries, crs="EPSG:32632").to_parquet(path)
    with pytest.raises(ValueError, match="point"):
        saga.natural_neighbour_interpolation(str(path), str(tmp_path / "out.tif"), "v", 10.0)


@pytest.mark.parametrize(
    ("locations", "values", "expected"),
    [
        ([(0, 0), (100, 0)], [1.0, 2.0], "2 distinct location"),
        ([(0, 0), (50, 0), (100, 0)], [1.0, 2.0, 3.0], "all on one line"),
        ([(0, 0), (0, 0), (100, 0), (0, 100)], [1.0, 9.0, 3.0, 4.0], "more than one value"),
    ],
)
def test_degenerate_samples_are_refused_before_saga(locations, values, expected, monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    source = _points(tmp_path, values, locations)
    with pytest.raises(ValueError, match=expected):
        saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0)


@pytest.mark.parametrize("values", [[-100000.0, 0.0, 0.0, 0.0], [-99999.0, 1.0, 2.0, 3.0]])
def test_sentinel_bracketing_range_is_refused_before_saga(values, monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    source = _points(tmp_path, values)
    with pytest.raises(ValueError, match="-99999"):
        saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0)


def test_saga_command_uses_sibson_template_and_no_extrapolation(monkeypatch, tmp_path):
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    calls = _fake_saga(monkeypatch, tmp_path)
    saga = _saga_module()
    source = _points(tmp_path, [7.0] * 4)
    result = saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0)
    command, kwargs = next(item for item in calls if "grid_gridding" in item[0])
    assert command[1:3] == ["grid_gridding", "3"]
    assert command[command.index("-METHOD") + 1] == "1"
    assert command[command.index("-WEIGHT") + 1] == "0"
    assert command[command.index("-TARGET_DEFINITION") + 1] == "1"
    assert pathlib.Path(command[command.index("-TARGET_TEMPLATE") + 1]).is_relative_to(tmp_path)
    assert pathlib.Path(kwargs["cwd"]).is_relative_to(tmp_path)
    assert kwargs["shell"] is False
    assert kwargs["capture_output"] is True
    assert kwargs["timeout"] == 900
    assert result["shape"] == [10, 10]
    assert result["valid_cells"] == result["total_cells"] == 100
    assert result["engine_used"] == "saga"
    record = json.loads(pathlib.Path(result["provenance"]).read_text(encoding="utf-8"))
    assert record["parameters"]["field_name"] == "v"
    assert record["parameters"]["cell_size"] == 10.0
    assert record["parameters"]["target_definition"] == 1
    assert record["parameters"]["target_template"] == "internal template"
    assert any("temporary GeoPackage" in note for note in record["notes"])
    assert "9.12.4" in record["engine"]["version"]


def test_exit_zero_with_only_nodata_fails_with_manifest(monkeypatch, tmp_path):
    _fake_saga(monkeypatch, tmp_path, value=-99999.0)
    saga = _saga_module()
    source = _points(tmp_path, [7.0] * 4)
    output = tmp_path / "empty.tif"
    with pytest.raises(verify.VerificationError, match="result_not_empty"):
        saga.natural_neighbour_interpolation(source, str(output), "v", 10.0)
    manifests = list(tmp_path.glob("empty.tif*provenance.json"))
    assert len(manifests) == 1
    record = json.loads(manifests[0].read_text(encoding="utf-8"))
    failed = [check["name"] for check in record["verification"] if not check["passed"]]
    assert "result_not_empty" in failed


@pytest.mark.parametrize("returncode", [0, 7])
def test_nonzero_exit_or_missing_output_fails_with_manifest(returncode, monkeypatch, tmp_path):
    _fake_saga(monkeypatch, tmp_path, returncode=returncode, create_output=False)
    saga = _saga_module()
    source = _points(tmp_path, [7.0] * 4)
    output = tmp_path / "failed.tif"
    with pytest.raises(RuntimeError, match="SAGA"):
        saga.natural_neighbour_interpolation(source, str(output), "v", 10.0)
    assert list(tmp_path.glob("failed.tif*provenance.json"))


def test_identical_duplicates_are_recorded_not_counted_twice(monkeypatch, tmp_path):
    frames = []
    _fake_saga(monkeypatch, tmp_path, source_frames=frames)
    saga = _saga_module()
    source = _points(
        tmp_path,
        [7.0, 7.0, 7.0, 7.0, 7.0],
        [(0, 0), (0, 0), (100, 0), (0, 100), (100, 100)],
    )
    result = saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0)
    record = json.loads(pathlib.Path(result["provenance"]).read_text(encoding="utf-8"))
    assert any("repeat a location" in note for note in record["notes"])
    assert len(frames) == 1
    assert len(frames[0]) == 4
    assert set(frames[0]["v"]) == {7.0}
    assert set(frames[0].geom_type) == {"Point"}


def test_preexisting_gdal_sidecar_is_refused_before_saga(monkeypatch, tmp_path):
    saga = _forbid_saga(monkeypatch, tmp_path)
    source = _points(tmp_path, [7.0] * 4)
    output = tmp_path / "out.tif"
    pathlib.Path(f"{output}.aux.xml").write_text("<PAMDataset/>", encoding="utf-8")
    with pytest.raises(ValueError, match="beside it"):
        saga.natural_neighbour_interpolation(source, str(output), "v", 10.0)
    assert not output.exists()


HAS_SAGA = bool(stacks._saga_cmd())
REAL_SAGA = pytest.mark.skipif(not HAS_SAGA, reason="SAGA is not installed on this machine")


def _read(path):
    rasterio = pytest.importorskip("rasterio")
    with rasterio.open(path) as source:
        return source.read(1, masked=True)


def _cell_centres(path):
    rasterio = pytest.importorskip("rasterio")
    with rasterio.open(path) as source:
        rows, cols = np.indices((source.height, source.width))
        xs, ys = rasterio.transform.xy(source.transform, rows, cols, offset="center")
        return np.asarray(xs).reshape(rows.shape), np.asarray(ys).reshape(rows.shape)


def _plane(x, y):
    return 2.0 * x + 3.0 * y + 5.0


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_one_hot_square_is_sibson_not_tin(tmp_path):
    saga = _saga_module()
    source = _points(tmp_path, [0.0, 0.0, 0.0, 100.0])
    output = tmp_path / "one_hot.tif"
    saga.natural_neighbour_interpolation(source, str(output), "v", 20.0)
    values = _read(output)
    xs, ys = _cell_centres(output)
    centre = (xs == 50) & (ys == 50)
    assert float(values[centre][0]) == pytest.approx(25.0)


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_reproduces_a_plane_at_cell_centres(tmp_path):
    saga = _saga_module()
    locations = [*_SQUARE, (50, 50), (30, 80)]
    source = _points(tmp_path, [_plane(x, y) for x, y in locations], locations)
    output = tmp_path / "plane.tif"
    saga.natural_neighbour_interpolation(source, str(output), "v", 20.0)
    values = _read(output)
    xs, ys = _cell_centres(output)
    assert float(np.abs(values - _plane(xs, ys)).max()) < 1e-4


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_does_not_extrapolate_outside_the_hull(tmp_path):
    saga = _saga_module()
    locations = [(0, 0), (100, 0), (0, 100)]
    source = _points(tmp_path, [_plane(x, y) for x, y in locations], locations)
    output = tmp_path / "triangle.tif"
    result = saga.natural_neighbour_interpolation(source, str(output), "v", 10.0)
    values = _read(output)
    xs, ys = _cell_centres(output)
    inside = xs + ys <= 100
    assert (np.ma.getmaskarray(values) == ~inside).all()
    assert result["valid_cells"] == int(inside.sum())
    assert result["total_cells"] == 100


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_keeps_a_non_divisible_extent_on_the_internal_template(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    saga = _saga_module()
    locations = [(0, 0), (95, 0), (0, 95), (95, 95)]
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0], locations)
    output = tmp_path / "fitted.tif"
    result = saga.natural_neighbour_interpolation(source, str(output), "v", 25.0)
    assert result["shape"] == [4, 4]
    with rasterio.open(output) as written:
        assert written.transform == rasterio.transform.from_origin(0, 95, 25, 25)
        assert written.transform * (4, 0) == (100, 95)
        assert written.transform * (0, 4) == (0, -5)


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_minus_32768_is_a_measurement_not_nodata(tmp_path):
    saga = _saga_module()
    source = _points(tmp_path, [-32769.0, -32767.0, -32769.0, -32767.0])
    output = tmp_path / "low.tif"
    saga.natural_neighbour_interpolation(source, str(output), "v", 20.0)
    values = _read(output)
    xs, ys = _cell_centres(output)
    centre = (xs == 50) & (ys == 50)
    assert not np.ma.getmaskarray(values)[centre][0]
    assert float(values[centre][0]) == pytest.approx(-32768.0)


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_multipoint_parts_inherit_the_row_value(tmp_path):
    saga = _saga_module()
    path = tmp_path / "multi.parquet"
    gpd.GeoDataFrame(
        {"v": [40.0]}, geometry=[MultiPoint(_SQUARE)], crs="EPSG:32632"
    ).to_parquet(path)
    output = tmp_path / "multi.tif"
    result = saga.natural_neighbour_interpolation(str(path), str(output), "v", 20.0)
    values = _read(output)
    assert result["valid_cells"] == 25
    assert float(values.min()) == pytest.approx(40.0)
    assert float(values.max()) == pytest.approx(40.0)
    record = json.loads(pathlib.Path(result["provenance"]).read_text(encoding="utf-8"))
    assert any("MultiPoint" in note for note in record["notes"])


@REAL_SAGA
@pytest.mark.slow
def test_real_saga_custom_crs_and_second_run_are_read_from_disk(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    saga = _saga_module()
    custom = (
        "+proj=tmerc +lat_0=41.9 +lon_0=12.5 +k=1 +x_0=1000 +y_0=2000 "
        "+ellps=GRS80 +units=m +no_defs"
    )
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0], crs=custom)
    output = tmp_path / "same.tif"
    first = saga.natural_neighbour_interpolation(source, str(output), "v", 10.0)
    assert first["shape"] == [10, 10]
    second = saga.natural_neighbour_interpolation(source, str(output), "v", 20.0)
    assert second["shape"] == [5, 5]
    assert _read(output).shape == (5, 5)
    with rasterio.open(output) as written:
        assert verify.same_crs(written.crs, custom)
    record = json.loads(pathlib.Path(second["provenance"]).read_text(encoding="utf-8"))
    assert record["engine"]["name"] == "SAGA GIS"
    assert "9.12.4" in record["engine"]["version"]
    assert record["parameters"]["method_name"] == "Sibson"
    assert record["parameters"]["weight"] == 0
    assert record["parameters"]["cell_size"] == 20.0


def test_saga_environment_excludes_secrets_and_confines_home(monkeypatch, tmp_path):
    saga = _saga_module()
    monkeypatch.setenv("MAPSMITH_TEST_SECRET", "must-not-reach-the-child")
    executable = tmp_path / "QGIS 4.2.3/apps/saga/saga_cmd.exe"
    env = saga._environment(str(executable), tmp_path)
    assert "MAPSMITH_TEST_SECRET" not in env
    assert env["HOME"] == str(tmp_path)
    assert env["USERPROFILE"] == str(tmp_path)
    assert env["APPDATA"] == str(tmp_path)
    assert env["LOCALAPPDATA"] == str(tmp_path)


@pytest.mark.parametrize("phase", ["version", "grid"])
def test_transient_native_start_failure_is_retried_with_a_note(phase, monkeypatch, tmp_path):
    calls = _fake_saga(
        monkeypatch, tmp_path, startup_failures=2, failing_phase=phase
    )
    saga = _saga_module()
    source = _points(tmp_path, [7.0] * 4)
    result = saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0)
    attempted = [
        command
        for command, _kwargs in calls
        if ("--version" in command) == (phase == "version")
    ]
    assert len(attempted) == 3
    record = json.loads(pathlib.Path(result["provenance"]).read_text(encoding="utf-8"))
    assert any("attempt" in note for note in record["notes"])


def test_persistent_native_start_failure_is_not_hidden(monkeypatch, tmp_path):
    calls = _fake_saga(
        monkeypatch,
        tmp_path,
        startup_failures=3,
        create_output=False,
    )
    saga = _saga_module()
    source = _points(tmp_path, [7.0] * 4)
    output = tmp_path / "out.tif"
    with pytest.raises(RuntimeError, match="SAGA"):
        saga.natural_neighbour_interpolation(source, str(output), "v", 10.0)
    versions = [command for command, _kwargs in calls if "--version" in command]
    assert len(versions) == 3
    manifests = list(tmp_path.glob("out.tif*provenance.json"))
    assert len(manifests) == 1
    record = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert record["engine"]["version"] == "unknown"
    assert any("failed after 3/3 attempts" in note for note in record["notes"])


def test_natural_neighbour_catalog_contract_and_discovery():
    entry = next(op for op in catalog.OPERATIONS if op["name"] == "natural_neighbour_interpolation")
    assert entry["status"] == "available"
    assert entry["produces"] == "dataset:raster"
    assert entry["applicability"] == {
        "inputs": ["vector"],
        "requires_projected_crs": True,
        "dataset_inputs": 1,
        "geometry": ["point"],
    }
    parameters = {parameter["name"]: parameter for parameter in entry["parameters"]}
    assert set(parameters) == {"points_path", "output_path", "field_name", "cell_size"}
    assert parameters["cell_size"]["required"] is True
    assert parameters["cell_size"]["exclusive_minimum"] == 0
    for phrase in ("idw_interpolation", "tin_interpolation", "voronoi_polygons", "Refused"):
        assert phrase in entry["description"] or phrase in entry["distinguishes"]
    answer = catalog.search("Sibson natural neighbour", limit=3, detail=True, engine="lexical")
    assert "natural_neighbour_interpolation" in [op["name"] for op in catalog.entries(answer)]


def test_missing_saga_is_an_actionable_engine_error(monkeypatch, tmp_path):
    source = _points(tmp_path, [0.0, 0.0, 0.0, 100.0])
    current = Plan.model_validate({
        "steps": [{
            "id": "surface",
            "operation": "natural_neighbour_interpolation",
            "arguments": {
                "points_path": source,
                "output_path": str(tmp_path / "out.tif"),
                "field_name": "v",
                "cell_size": 20.0,
            },
        }]
    })
    monkeypatch.setattr(dispatch, "available_engines", lambda: {"saga": False})
    report = validate(current)
    assert [issue.code for issue in report.errors] == ["ENGINE_NOT_AVAILABLE"]
    assert "saga_cmd" in report.errors[0].message
    assert "pip install" not in report.errors[0].message


def test_natural_neighbour_requires_raster_as_well_as_saga(monkeypatch, tmp_path):
    from mapsmith.plans.brief import engine_requirements

    source = _points(tmp_path, [0.0, 0.0, 0.0, 100.0])
    current = Plan.model_validate({
        "steps": [{
            "id": "surface",
            "operation": "natural_neighbour_interpolation",
            "arguments": {
                "points_path": source,
                "output_path": str(tmp_path / "out.tif"),
                "field_name": "v",
                "cell_size": 20.0,
            },
        }]
    })
    monkeypatch.setattr(dispatch, "available_engines", lambda: {"saga": True, "raster": False})
    report = validate(current)
    assert [issue.code for issue in report.errors] == ["MISSING_EXTRA"]
    assert "pip install mapsmith[raster]" in report.errors[0].message
    requirements = {item["engine"]: item for item in engine_requirements(current)}
    assert requirements["saga"]["available"] is True
    assert requirements["raster"]["available"] is False
    assert requirements["raster"]["extra"] == "raster"


@REAL_SAGA
@pytest.mark.slow
def test_real_run_operation_and_typed_plan(tmp_path):
    from mapsmith.server import run_operation

    source = _points(tmp_path, [0.0, 0.0, 0.0, 100.0])
    direct = run_operation(
        "natural_neighbour_interpolation",
        {
            "points_path": source,
            "output_path": str(tmp_path / "direct.tif"),
            "field_name": "v",
            "cell_size": 20.0,
        },
    )
    assert direct["ran"] is True, direct
    values = _read(direct["output"])
    xs, ys = _cell_centres(direct["output"])
    assert float(values[(xs == 50) & (ys == 50)][0]) == pytest.approx(25.0)

    current = Plan.model_validate({
        "goal": "one Sibson surface",
        "steps": [{
            "id": "surface",
            "operation": "natural_neighbour_interpolation",
            "arguments": {
                "points_path": source,
                "output_path": str(tmp_path / "planned.tif"),
                "field_name": "v",
                "cell_size": 20.0,
            },
        }],
    })
    result = execute(current)
    assert result["executed"] is True, result
    assert result["plan_manifest"]
    assert result["steps"][0]["engine_used"] == "saga"
    assert _read(result["steps"][0]["output"]).shape == (5, 5)


@pytest.mark.parametrize(
    "values",
    [
        [-99998.9999, -99998.9999, -99998.9999, -99990.0],
        [-99999.0001, -99999.0001, -99999.0001, -100000.0],
    ],
)
@REAL_SAGA
@pytest.mark.slow
def test_real_saga_refuses_values_that_float32_rounds_to_nodata(values, tmp_path):
    saga = _saga_module()
    source = _points(tmp_path, values)
    with pytest.raises(ValueError, match="-99999"):
        saga.natural_neighbour_interpolation(source, str(tmp_path / "out.tif"), "v", 1.0)
