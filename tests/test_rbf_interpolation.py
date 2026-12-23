from __future__ import annotations

import json
import subprocess
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import Point

from mapsmith import catalog, verify
from mapsmith.engines import dispatch, whitebox_engine
from mapsmith.plans import Plan, execute, validate

_SQUARE = [(0, 0), (100, 0), (0, 100), (100, 100)]


def _points(tmp_path, values, locations=_SQUARE, *, crs="EPSG:32632", name="points"):
    path = tmp_path / f"{name}.parquet"
    gpd.GeoDataFrame(
        {"v": values}, geometry=[Point(*xy) for xy in locations], crs=crs
    ).to_parquet(path)
    return str(path)


def _forbid_whitebox(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("Whitebox was invoked before validation completed")

    monkeypatch.setattr(whitebox_engine, "_require", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)


@pytest.mark.parametrize(
    ("values", "asked", "expected"),
    [
        ([1.0, 2.0, 3.0, 4.0], "", "field_name is required"),
        ([1.0, 2.0, 3.0, 4.0], "missing", "is not present"),
        (["1", "2", "3", "4"], "v", "not a number"),
        ([True, False, True, False], "v", "not a number"),
        ([1.0, None, 3.0, 4.0], "v", "no finite value"),
        ([1.0, np.nan, 3.0, 4.0], "v", "no finite value"),
        ([1.0, np.inf, 3.0, 4.0], "v", "no finite value"),
    ],
)
def test_rbf_invalid_fields_are_refused_before_whitebox(values, asked, expected, monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(tmp_path, values)
    with pytest.raises(ValueError, match=expected):
        whitebox_engine.rbf_interpolation(
            source, str(tmp_path / "out.tif"), asked, 10.0, 0.5
        )


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("cell_size", 0.0),
        ("cell_size", -1.0),
        ("cell_size", float("nan")),
        ("cell_size", float("inf")),
        ("cell_size", True),
        ("weight", 0.0),
        ("weight", -0.5),
        ("weight", float("nan")),
        ("weight", float("inf")),
        ("weight", True),
        ("radius", -1.0),
        ("radius", float("nan")),
        ("radius", float("inf")),
        ("radius", True),
        ("min_points", -1),
        ("min_points", 1.5),
        ("min_points", True),
    ],
)
def test_rbf_invalid_numeric_parameters_are_refused(parameter, value, monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    arguments = {"cell_size": 10.0, "weight": 0.5, parameter: value}
    with pytest.raises(ValueError, match=parameter):
        whitebox_engine.rbf_interpolation(
            source, str(tmp_path / "out.tif"), "v", **arguments
        )


@pytest.mark.parametrize(
    ("crs", "expected"),
    [(None, "CRS"), ("EPSG:4326", "geographic CRS"), ("EPSG:4978", "projected CRS")],
)
def test_rbf_invalid_crs_is_refused_before_whitebox(crs, expected, monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0], crs=crs)
    with pytest.raises(ValueError, match=expected):
        whitebox_engine.rbf_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0, 0.5)


@pytest.mark.parametrize("kind", ["null", "empty", "polygon"])
def test_rbf_non_point_rows_are_refused_before_whitebox(kind, monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    geometries = [Point(*xy) for xy in _SQUARE]
    geometries[1] = {"null": None, "empty": Point(), "polygon": Point(0, 0).buffer(1)}[kind]
    path = tmp_path / "invalid.parquet"
    gpd.GeoDataFrame({"v": [1.0, 2.0, 3.0, 4.0]}, geometry=geometries, crs="EPSG:32632").to_parquet(path)
    with pytest.raises(ValueError, match="point"):
        whitebox_engine.rbf_interpolation(str(path), str(tmp_path / "out.tif"), "v", 10.0, 0.5)


@pytest.mark.parametrize(
    ("locations", "values", "expected"),
    [
        ([], [], "no points"),
        ([(0, 0), (100, 0)], [1.0, 2.0], "2 distinct location"),
        ([(0, 0), (50, 0), (100, 0)], [1.0, 2.0, 3.0], "all on one line"),
    ],
)
def test_rbf_degenerate_samples_are_refused_before_whitebox(locations, values, expected, monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(tmp_path, values, locations)
    with pytest.raises(ValueError, match=expected):
        whitebox_engine.rbf_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0, 0.5)


def test_rbf_rejects_conflicting_duplicates(monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(
        tmp_path,
        [1.0, 9.0, 3.0, 4.0],
        [(0, 0), (0, 0), (100, 0), (0, 100)],
    )
    with pytest.raises(ValueError, match="more than one value"):
        whitebox_engine.rbf_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0, 0.5)


@pytest.mark.parametrize("value", [-32768.0, -32767.9, -32768.5, -32769.0])
def test_rbf_rejects_inputs_near_nodata(value, monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(tmp_path, [value, 1.0, 2.0, 3.0])
    with pytest.raises(ValueError, match="-32768"):
        whitebox_engine.rbf_interpolation(source, str(tmp_path / "out.tif"), "v", 10.0, 0.5)


HAS_WHITEBOX = find_spec("whitebox_workflows") is not None
REAL_WHITEBOX = pytest.mark.skipif(not HAS_WHITEBOX, reason="Whitebox is not installed")


def _read(path):
    rasterio = pytest.importorskip("rasterio")
    with rasterio.open(path) as source:
        return source.read(1, masked=True)


def _manifest(result):
    return json.loads(Path(result["provenance"]).read_text(encoding="utf-8"))


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_exact_gaussian_matches_numpy(tmp_path):
    locations = [(0.0, 0.0), (2.0, 0.0), (0.0, 2.0)]
    source = _points(tmp_path, [1.0, 2.0, 4.0], locations)
    coordinates = np.asarray(locations)
    distances = np.linalg.norm(coordinates[:, None, :] - coordinates[None, :, :], axis=2)
    kernel = np.exp(-((0.5 * distances) ** 2))
    coefficients = np.linalg.solve(kernel, np.asarray([1.0, 2.0, 4.0]))
    query_distances = np.linalg.norm(coordinates - np.asarray([1.5, 0.5]), axis=1)
    expected = np.exp(-((0.5 * query_distances) ** 2)) @ coefficients
    assert expected == pytest.approx(2.3659452428719963)

    output = tmp_path / "gaussian.tif"
    result = whitebox_engine.rbf_interpolation(
        source, str(output), "v", 1.0, 0.5, min_points=3
    )
    assert float(_read(output)[1, 1]) == pytest.approx(expected, abs=1e-12)
    record = _manifest(result)
    assert record["parameters"]["func_type"] == "gaussian"
    assert record["parameters"]["poly_order"] == "none"
    assert record["parameters"]["approximate_mode"] is False
    assert record["parameters"]["effective_min_points"] == 3
    assert result["engine_used"] == "whitebox"


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_keeps_the_exact_grid_and_effective_neighbours(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    locations = [(0, 0), (95, 0), (0, 95), (95, 95)]
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0], locations)
    output = tmp_path / "grid.tif"
    result = whitebox_engine.rbf_interpolation(
        source, str(output), "v", 25.0, 0.5
    )
    assert result["shape"] == [4, 4]
    with rasterio.open(output) as written:
        assert written.transform == rasterio.transform.from_origin(0, 95, 25, 25)
    record = _manifest(result)
    assert record["parameters"]["effective_min_points"] == 4
    assert record["parameters"]["cell_size"] == 25.0
    assert record["parameters"]["weight"] == 0.5


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_honours_a_sample_on_a_cell_centre(tmp_path):
    locations = [*_SQUARE, (50, 50)]
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0, 99.0], locations)
    output = tmp_path / "sample.tif"
    whitebox_engine.rbf_interpolation(source, str(output), "v", 20.0, 0.5)
    assert float(_read(output)[2, 2]) == pytest.approx(99.0)


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_does_not_fill_outside_hull_or_claim_every_hull_edge(tmp_path):
    locations = [(0, 0), (100, 0), (0, 100)]
    source = _points(tmp_path, [1.0, 2.0, 3.0], locations)
    output = tmp_path / "triangle.tif"
    result = whitebox_engine.rbf_interpolation(
        source, str(output), "v", 10.0, 0.5, min_points=3
    )
    rasterio = pytest.importorskip("rasterio")
    values = _read(output)
    with rasterio.open(output) as written:
        rows, cols = np.indices(values.shape)
        xs, ys = rasterio.transform.xy(written.transform, rows, cols, offset="center")
        xs = np.asarray(xs).reshape(rows.shape)
        ys = np.asarray(ys).reshape(rows.shape)
    outside = xs + ys > 100
    assert np.ma.getmaskarray(values)[outside].all()
    assert result["valid_cells"] > 0


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_custom_crs_and_second_write_are_read_from_disk(tmp_path):
    rasterio = pytest.importorskip("rasterio")
    custom = (
        "+proj=tmerc +lat_0=41.9 +lon_0=12.5 +k=1 +x_0=1000 +y_0=2000 "
        "+ellps=GRS80 +units=m +no_defs"
    )
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0], crs=custom)
    output = tmp_path / "same.tif"
    first = whitebox_engine.rbf_interpolation(source, str(output), "v", 10.0, 0.5)
    assert first["shape"] == [10, 10]
    second = whitebox_engine.rbf_interpolation(source, str(output), "v", 20.0, 0.5)
    assert second["shape"] == [5, 5]
    assert _read(output).shape == (5, 5)
    with rasterio.open(output) as written:
        assert written.crs is not None
        assert written.crs.to_dict()["proj"] == "tmerc"
    assert _manifest(second)["parameters"]["cell_size"] == 20.0


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_radius_is_not_a_hard_cutoff(tmp_path):
    source = _points(tmp_path, [0.0, 0.0, 0.0, 100.0])
    unlimited = tmp_path / "unlimited.tif"
    narrow = tmp_path / "narrow.tif"
    whitebox_engine.rbf_interpolation(
        source, str(unlimited), "v", 20.0, 0.5, radius=0.0, min_points=4
    )
    whitebox_engine.rbf_interpolation(
        source, str(narrow), "v", 20.0, 0.5, radius=1.0, min_points=4
    )
    left, right = _read(unlimited), _read(narrow)
    assert (np.ma.getmaskarray(left) == np.ma.getmaskarray(right)).all()
    assert np.ma.allclose(left, right)


def _fake_whitebox(
    monkeypatch,
    tmp_path,
    *,
    raw_value=1.0,
    wrong_shape=False,
    transform_override=None,
    partial_nan=False,
):
    calls = []

    class Result:
        def metadata(self):
            return SimpleNamespace(rows=5 if wrong_shape else 4, columns=5 if wrong_shape else 4)

        def crs_epsg(self):
            return 32632

    def interpolate(**kwargs):
        calls.append(kwargs)
        return Result()

    def write_raster(_result, output_path):
        rasterio = pytest.importorskip("rasterio")
        from rasterio.transform import from_origin

        transform = transform_override or from_origin(0, 100, 25, 25)
        data = np.full((4, 4), raw_value, dtype="float64")
        if partial_nan:
            data[0, 0] = np.nan
        with rasterio.open(
            output_path,
            "w",
            driver="GTiff",
            height=5 if wrong_shape else 4,
            width=5 if wrong_shape else 4,
            count=1,
            dtype="float64",
            crs="EPSG:32632",
            transform=transform,
            nodata=-32768.0,
        ) as target:
            target.write(data, 1)

    environment = SimpleNamespace(
        verbose=True,
        raster=SimpleNamespace(
            general=SimpleNamespace(radial_basis_function_interpolation=interpolate)
        ),
        read_vector=lambda path: object(),
        write_raster=write_raster,
    )
    monkeypatch.setattr(
        whitebox_engine,
        "_require",
        lambda: SimpleNamespace(WbEnvironment=lambda: environment),
    )
    return calls


@pytest.mark.parametrize("raw_value", [-32768.0, -32767.9])
def test_rbf_raw_overshoot_near_nodata_is_rejected_with_manifest(raw_value, monkeypatch, tmp_path):
    calls = _fake_whitebox(monkeypatch, tmp_path, raw_value=raw_value)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    output = tmp_path / "collision.tif"
    with pytest.raises(verify.VerificationError, match="x-mapsmith:nodata_collision"):
        whitebox_engine.rbf_interpolation(source, str(output), "v", 25.0, 0.5)
    assert calls[0]["approximate_mode"] is False
    manifests = list(tmp_path.glob("collision.tif*provenance.json"))
    assert len(manifests) == 1
    record = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert "x-mapsmith:nodata_collision" in [check["name"] for check in record["verification"] if not check["passed"]]


def test_rbf_wrong_output_shape_fails_with_manifest(monkeypatch, tmp_path):
    _fake_whitebox(monkeypatch, tmp_path, wrong_shape=True)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    output = tmp_path / "wrong.tif"
    with pytest.raises(Exception, match="shape_preserved"):
        whitebox_engine.rbf_interpolation(source, str(output), "v", 25.0, 0.5)
    assert list(tmp_path.glob("wrong.tif*provenance.json"))


def test_rbf_missing_whitebox_names_the_extra(monkeypatch, tmp_path):
    def missing():
        raise ImportError("requires the whitebox extra: pip install mapsmith[whitebox]")

    monkeypatch.setattr(whitebox_engine, "_require", missing)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    with pytest.raises(ImportError, match=r"mapsmith\[whitebox\]"):
        whitebox_engine.rbf_interpolation(source, str(tmp_path / "out.tif"), "v", 25.0, 0.5)


def test_rbf_preexisting_sidecar_is_refused_before_whitebox(monkeypatch, tmp_path):
    _forbid_whitebox(monkeypatch)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    output = tmp_path / "out.tif"
    Path(f"{output}.aux.xml").write_text("<PAMDataset/>", encoding="utf-8")
    with pytest.raises(ValueError, match="beside it"):
        whitebox_engine.rbf_interpolation(source, str(output), "v", 25.0, 0.5)


def test_rbf_catalog_contract_and_discovery():
    entry = next(op for op in catalog.OPERATIONS if op["name"] == "rbf_interpolation")
    assert entry["status"] == "available"
    assert entry["produces"] == "dataset:raster"
    assert entry["applicability"] == {
        "inputs": ["vector"],
        "requires_projected_crs": True,
        "dataset_inputs": 1,
        "geometry": ["point"],
    }
    parameters = {parameter["name"]: parameter for parameter in entry["parameters"]}
    assert set(parameters) == {
        "points_path", "output_path", "field_name", "cell_size", "weight", "radius", "min_points"
    }
    assert parameters["weight"]["required"] is True
    assert parameters["weight"]["exclusive_minimum"] == 0
    assert parameters["cell_size"]["exclusive_minimum"] == 0
    assert parameters["radius"]["minimum"] == 0
    assert parameters["min_points"]["minimum"] == 0
    for phrase in (
        "idw_interpolation", "tin_interpolation", "natural_neighbour_interpolation",
        "voronoi_polygons", "approximate", "Refused", "not a hard cutoff",
    ):
        assert phrase in entry["description"] or phrase in entry["distinguishes"]
    answer = catalog.search("exact Gaussian RBF surface", limit=3, detail=True, engine="lexical")
    assert "rbf_interpolation" in [op["name"] for op in catalog.entries(answer)]


def test_rbf_missing_whitebox_is_an_actionable_plan_error(monkeypatch, tmp_path):
    source = _points(tmp_path, [1.0, 2.0, 4.0], [(0, 0), (2, 0), (0, 2)])
    current = Plan.model_validate({
        "steps": [{
            "id": "surface",
            "operation": "rbf_interpolation",
            "arguments": {
                "points_path": source,
                "output_path": str(tmp_path / "out.tif"),
                "field_name": "v",
                "cell_size": 1.0,
                "weight": 0.5,
                "min_points": 3,
            },
        }]
    })
    monkeypatch.setattr(dispatch, "available_engines", lambda: {"whitebox": False})
    report = validate(current)
    assert [issue.code for issue in report.errors] == ["MISSING_EXTRA"]
    assert "mapsmith[whitebox]" in report.errors[0].message


@REAL_WHITEBOX
@pytest.mark.slow
def test_rbf_real_run_operation_and_typed_plan(tmp_path):
    from mapsmith.server import run_operation

    source = _points(tmp_path, [1.0, 2.0, 4.0], [(0, 0), (2, 0), (0, 2)])
    arguments = {
        "points_path": source,
        "field_name": "v",
        "cell_size": 1.0,
        "weight": 0.5,
        "min_points": 3,
    }
    direct = run_operation(
        "rbf_interpolation", {**arguments, "output_path": str(tmp_path / "direct.tif")}
    )
    assert direct["ran"] is True, direct
    assert direct["engine_used"] == "whitebox"
    assert float(_read(direct["output"])[1, 1]) == pytest.approx(2.3659452428719963)

    current = Plan.model_validate({
        "goal": "one exact Gaussian RBF surface",
        "steps": [{
            "id": "surface",
            "operation": "rbf_interpolation",
            "arguments": {**arguments, "output_path": str(tmp_path / "planned.tif")},
        }],
    })
    result = execute(current)
    assert result["executed"] is True, result
    assert result["plan_manifest"]
    assert result["steps"][0]["engine_used"] == "whitebox"
    assert float(_read(result["steps"][0]["output"])[1, 1]) == pytest.approx(
        2.3659452428719963
    )


@pytest.mark.parametrize(
    ("raw_value", "partial_nan"),
    [(np.inf, False), (-np.inf, False), (1.0, True)],
)
def test_rbf_nonfinite_output_is_rejected_with_manifest(raw_value, partial_nan, monkeypatch, tmp_path):
    _fake_whitebox(
        monkeypatch, tmp_path, raw_value=raw_value, partial_nan=partial_nan
    )
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    output = tmp_path / "infinite.tif"
    with pytest.raises(verify.VerificationError, match="x-mapsmith:values_finite"):
        whitebox_engine.rbf_interpolation(source, str(output), "v", 25.0, 0.5)
    manifests = list(tmp_path.glob("infinite.tif*provenance.json"))
    assert len(manifests) == 1
    record = json.loads(manifests[0].read_text(encoding="utf-8"))
    failed = [check["name"] for check in record["verification"] if not check["passed"]]
    assert "x-mapsmith:values_finite" in failed


@pytest.mark.parametrize(
    "transform",
    [
        (1.0, 100.0, 25.0, 25.0),
        (0.0, 99.0, 25.0, 25.0),
        (0.0, 100.0, 20.0, 20.0),
        (0.0, 100.0, 25.0, 25.0),
    ],
)
def test_rbf_wrong_transform_is_rejected_with_manifest(transform, monkeypatch, tmp_path):
    rasterio = pytest.importorskip("rasterio")
    _fake_whitebox(
        monkeypatch,
        tmp_path,
        transform_override=rasterio.transform.from_origin(*transform),
    )
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    output = tmp_path / "shifted.tif"
    if transform == (0.0, 100.0, 25.0, 25.0):
        result = whitebox_engine.rbf_interpolation(source, str(output), "v", 25.0, 0.5)
        assert result["verified"] is True
        return
    with pytest.raises(verify.VerificationError, match="shape_preserved"):
        whitebox_engine.rbf_interpolation(source, str(output), "v", 25.0, 0.5)
    manifests = list(tmp_path.glob("shifted.tif*provenance.json"))
    assert len(manifests) == 1
    record = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert "shape_preserved" in [check["name"] for check in record["verification"] if not check["passed"]]


@pytest.mark.parametrize(
    ("setting", "limit", "radius", "min_points"),
    [
        ("MAPSMITH_MAX_RBF_NEIGHBOURS", "3", 0.0, 4),
        ("MAPSMITH_MAX_RBF_SOLVE_WORK", "1", 0.0, 4),
        ("MAPSMITH_MAX_RBF_NEIGHBOURS", "3", 1.0, 1),
    ],
)
def test_rbf_solver_work_is_bounded_before_whitebox(
    setting, limit, radius, min_points, monkeypatch, tmp_path
):
    monkeypatch.setenv(setting, limit)

    def forbidden():
        raise AssertionError("Whitebox was reached before the exact-solver limit")

    monkeypatch.setattr(whitebox_engine, "_require", forbidden)
    source = _points(tmp_path, [1.0, 2.0, 3.0, 4.0])
    with pytest.raises(ValueError, match=setting):
        whitebox_engine.rbf_interpolation(
            source,
            str(tmp_path / "out.tif"),
            "v",
            25.0,
            0.5,
            radius=radius,
            min_points=min_points,
        )
