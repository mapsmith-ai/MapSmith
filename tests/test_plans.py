"""Typed plan DAG: every error code has a closed-form trigger; execution is exact."""

import dataclasses
import json
from pathlib import Path

import geopandas as gpd
import pytest
from pydantic import ValidationError
from shapely.geometry import LineString, Point, box

from mapsmith import catalog
from mapsmith.plans import Plan, execute, validate
from mapsmith.plans.registry import BINDINGS
from mapsmith.plans.validator import validate_structure


def codes(report):
    return [e.code for e in report.errors]


def make_plan(*steps, goal=""):
    return Plan.model_validate({"goal": goal, "steps": list(steps)})


@pytest.fixture()
def wells(tmp_path):
    gdf = gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[Point(9.19, 45.46), Point(9.30, 45.60)],  # ~15 km apart, EPSG:4326
        crs="EPSG:4326",
    )
    path = tmp_path / "wells.gpkg"
    gdf.to_file(path)
    return str(path)


@pytest.fixture()
def zone(tmp_path):
    """Mask polygon that contains only well 'a' (even after a 300 m buffer)."""
    gdf = gpd.GeoDataFrame(
        geometry=[box(9.15, 45.42, 9.23, 45.50)], crs="EPSG:4326"
    )
    path = tmp_path / "zone.parquet"
    gdf.to_parquet(path)
    return str(path)


# --- registry <-> catalog sync ---------------------------------------------------


def test_every_available_operation_is_bound_or_planning():
    available = {
        op["name"] for op in catalog.OPERATIONS
        if op["status"] == "available"
        and op["category"] not in {"planning", "visualization"}
    }
    assert available == set(BINDINGS)
    for name in BINDINGS:
        entry = next(op for op in catalog.OPERATIONS if op["name"] == name)
        assert entry["status"] == "available"


# --- schema-level rejections ------------------------------------------------------


def test_schema_rejects_bad_step_id_and_extra_fields():
    with pytest.raises(ValidationError):
        make_plan({"id": "NotValid!", "operation": "buffer_layer", "arguments": {}})
    with pytest.raises(ValidationError):
        make_plan(
            {"id": "ok", "operation": "buffer_layer", "arguments": {}, "invented": 1}
        )
    with pytest.raises(ValidationError):
        Plan.model_validate({"steps": []})  # empty plans are meaningless


# --- output contracts on DAG branches --------------------------------------------


def test_independent_branches_have_explicit_output_contracts(tmp_path):
    steps = [
        {
            "id": "names",
            "operation": "run_sql",
            "arguments": {
                "query": "SELECT name FROM streets",
                "output_path": str(tmp_path / "names.parquet"),
            },
            "output": {"kind": "table"},
        },
        {
            "id": "all_records",
            "operation": "run_sql",
            "arguments": {
                "query": "SELECT * FROM streets",
                "output_path": str(tmp_path / "all.parquet"),
            },
            "output": {"kind": "table"},
        },
        {
            "id": "main_road",
            "operation": "run_sql",
            "arguments": {
                "query": "SELECT * FROM streets WHERE name = 'Main Road'",
                "output_path": str(tmp_path / "main.parquet"),
            },
            "output": {"kind": "table"},
        },
    ]
    report = validate(make_plan(*steps))
    assert report.valid, codes(report)
    assert [step.output.kind for step in report_steps(steps)] == ["table", "table", "table"]


def report_steps(steps):
    return [make_plan(step).steps[0] for step in steps]


def test_output_kind_mismatch_is_refused(tmp_path):
    step = {
        "id": "wrong_kind",
        "operation": "run_sql",
        "arguments": {"query": "SELECT 1", "output_path": str(tmp_path / "out.parquet")},
        "output": {"kind": "raster"},
    }
    assert codes(validate(make_plan(step))) == ["OUTPUT_KIND_MISMATCH"]


def test_output_geometry_mismatch_is_refused(wells, tmp_path):
    step = {
        "id": "route",
        "operation": "network_shortest_path",
        "arguments": {
            "network_path": wells,
            "output_path": str(tmp_path / "route.parquet"),
            "from_x": 9.19,
            "from_y": 45.46,
            "to_x": 9.30,
            "to_y": 45.60,
            "tolerance": 0.001,
        },
        "output": {"kind": "vector", "geometry": "point"},
    }
    assert codes(validate(make_plan(step))) == ["OUTPUT_GEOMETRY_MISMATCH"]


def test_service_area_accepts_a_start_points_layer(wells, tmp_path):
    network = tmp_path / "network.gpkg"
    gpd.GeoDataFrame(
        geometry=[LineString([(9.19, 45.46), (9.30, 45.60)])], crs="EPSG:4326"
    ).to_file(network)
    step = {
        "id": "reachable",
        "operation": "service_area",
        "arguments": {
            "network_path": str(network),
            "start_points_path": wells,
            "output_path": str(tmp_path / "reachable.parquet"),
            "budget": 250.0,
            "tolerance": 0.001,
        },
        "output": {"kind": "vector", "geometry": "line", "cardinality": "unknown"},
    }
    report = validate(make_plan(step))
    assert report.valid, codes(report)


def test_output_cardinality_is_not_guaranteed_by_grouping(wells, tmp_path):
    step = {
        "id": "dissolve",
        "operation": "dissolve_layer",
        "arguments": {
            "input_path": wells,
            "output_path": str(tmp_path / "dissolve.parquet"),
            "by": "name",
        },
        "output": {"kind": "vector", "cardinality": "one"},
    }
    assert codes(validate(make_plan(step))) == ["OUTPUT_CARDINALITY_UNGUARANTEED"]


def test_legacy_plan_without_output_contract_is_still_valid(tmp_path):
    step = {
        "id": "legacy",
        "operation": "run_sql",
        "arguments": {"query": "SELECT 1", "output_path": str(tmp_path / "legacy.parquet")},
    }
    assert validate(make_plan(step)).valid


def test_legacy_plan_hash_does_not_change_with_optional_output_contracts():
    plan = make_plan({
        "id": "legacy", "operation": "run_sql", "arguments": {"query": "SELECT 1"},
    })
    assert plan.sha256() == "f752b39578918df826472c4d5d07a7dab52e49374eb619faa25a4077601a34d6"


def test_fixed_cardinality_and_kind_contradictions_are_refused(wells, tmp_path):
    centroid = {
        "id": "centroid", "operation": "centroid_layer",
        "arguments": {"input_path": wells, "output_path": str(tmp_path / "c.parquet")},
        "output": {"kind": "vector", "cardinality": "more"},
    }
    assert codes(validate(make_plan(centroid))) == ["OUTPUT_CARDINALITY_UNGUARANTEED"]

    from mapsmith.plans.validator import validate_structure

    table = {
        "id": "table", "operation": "run_sql",
        "arguments": {"query": "SELECT 1", "output_path": "table.parquet"},
        "output": {"kind": "table"},
    }
    buffered = {
        "id": "buffered", "operation": "buffer_layer",
        "arguments": {
            "input_path": "$table", "distance_meters": 10, "output_path": "buffer.parquet",
        },
        "output": {"kind": "vector", "geometry": "polygon"},
    }
    assert "INPUT_KIND_MISMATCH" in codes(validate_structure(make_plan(table, buffered)))

    literal = dict(buffered)
    literal["arguments"] = dict(buffered["arguments"], input_path="table.parquet")
    assert "INPUT_KIND_MISMATCH" in codes(validate(make_plan(table, literal)))

    buffered["output"] = {"kind": "vector", "cardinality": "more"}
    assert "OUTPUT_CARDINALITY_UNGUARANTEED" in codes(
        validate_structure(make_plan(buffered))
    )


# --- one closed-form trigger per error code ---------------------------------------


def test_unknown_operation_suggests_bm25_neighbors():
    report = validate(make_plan({"id": "s1", "operation": "bufffer", "arguments": {}}))
    assert codes(report) == ["UNKNOWN_OPERATION"]
    assert "buffer_layer" in report.errors[0].message


def test_planned_operation_is_rejected_explicitly():
    report = validate(make_plan({"id": "s1", "operation": "isochrone", "arguments": {}}))
    assert codes(report) == ["OPERATION_NOT_AVAILABLE"]


def test_nested_plans_are_rejected():
    report = validate(
        make_plan({"id": "s1", "operation": "execute_plan", "arguments": {}})
    )
    assert codes(report) == ["NESTED_PLAN"]


def test_interactive_operations_are_not_plannable():
    report = validate(
        make_plan({"id": "s1", "operation": "preview_map", "arguments": {}})
    )
    assert codes(report) == ["NOT_PLANNABLE"]


def test_vector_output_can_be_a_table_but_not_a_number(wells, tmp_path):
    step = {
        "id": "selected", "operation": "select_features",
        "arguments": {
            "input_path": wells, "output_path": str(tmp_path / "selected.parquet"),
            "by": "field_equals", "field": "name", "value": "a",
        },
        "output": {"kind": "table"},
    }
    assert validate(make_plan(step)).valid
    step["output"] = {"kind": "number"}
    assert codes(validate(make_plan(step))) == ["OUTPUT_KIND_MISMATCH"]


@pytest.mark.parametrize("validator", [validate_structure, validate])
def test_same_as_input_cardinality_follows_the_direct_upstream_guarantee(wells, tmp_path, validator):
    steps = [
        {
            "id": "selected", "operation": "select_features",
            "arguments": {
                "input_path": wells, "output_path": str(tmp_path / "selected.parquet"),
                "by": "field_equals", "field": "name", "value": "a",
            },
            "output": {"kind": "vector", "cardinality": "one"},
        },
        {
            "id": "buffered", "operation": "buffer_layer",
            "arguments": {
                "input_path": "$selected", "distance_meters": 10,
                "output_path": str(tmp_path / "buffered.parquet"),
            },
            "output": {"kind": "vector", "cardinality": "one"},
        },
    ]
    assert validator(make_plan(*steps)).valid
    steps[0]["output"]["cardinality"] = "unknown"
    assert codes(validator(make_plan(*steps))) == ["OUTPUT_CARDINALITY_UNGUARANTEED"]


def test_same_as_input_cardinality_requires_one_unambiguous_direct_guarantee(wells, tmp_path):
    from mapsmith.plans.models import OutputContract
    from mapsmith.plans.validator import _check_output_contract

    step = make_plan({
        "id": "buffered", "operation": "buffer_layer",
        "arguments": {
            "input_path": wells, "distance_meters": 10,
            "output_path": str(tmp_path / "buffered.parquet"),
        },
        "output": {"kind": "vector", "cardinality": "one"},
    }).steps[0]
    entry = next(op for op in catalog.OPERATIONS if op["name"] == "buffer_layer")
    errors = []
    _check_output_contract(
        step,
        entry,
        errors,
        direct_inputs=[
            OutputContract(kind="vector", cardinality="one"),
            OutputContract(kind="vector", cardinality="one"),
        ],
    )
    assert [error.code for error in errors] == ["OUTPUT_CARDINALITY_UNGUARANTEED"]


def test_execute_join_table_with_a_parquet_upstream_table(tmp_path):
    source = tmp_path / "leading-zero.parquet"
    gpd.GeoDataFrame(
        {"name": ["001"]}, geometry=[Point(9.19, 45.46)], crs="EPSG:4326"
    ).to_parquet(source)
    steps = [
        {
            "id": "inventory", "operation": "run_sql",
            "arguments": {
                "query": "SELECT '001' AS name, 9500 AS population",
                "output_path": str(tmp_path / "inventory.parquet"),
            },
            "output": {"kind": "table"},
        },
        {
            "id": "joined", "operation": "join_table",
            "arguments": {
                "input_path": str(source), "table_path": "$inventory", "on": "name",
                "output_path": str(tmp_path / "joined.parquet"),
            },
            "output": {"kind": "vector", "geometry": "point"},
        },
    ]
    result = execute(make_plan(*steps))
    assert result["executed"] is True, result
    joined = gpd.read_parquet(tmp_path / "joined.parquet")
    assert joined["name"].tolist() == ["001"]
    assert int(joined["population"].sum()) == 9500


def test_duplicate_step_ids(wells, tmp_path):
    out = str(tmp_path / "o.parquet")
    step = {
        "id": "same",
        "operation": "buffer_layer",
        "arguments": {"input_path": wells, "distance_meters": 10, "output_path": out},
    }
    step2 = dict(step, arguments=dict(step["arguments"], output_path=str(tmp_path / "p.parquet")))
    report = validate(make_plan(step, step2))
    assert "DUPLICATE_STEP_ID" in codes(report)


def test_missing_unknown_and_mistyped_arguments(wells, tmp_path):
    report = validate(
        make_plan(
            {
                "id": "s1",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": wells,
                    "distance_meters": "three hundred",  # WRONG_TYPE
                    "surprise": 1,  # UNKNOWN_ARGUMENT
                    # output_path missing -> MISSING_ARGUMENT
                },
            }
        )
    )
    assert sorted(codes(report)) == ["MISSING_ARGUMENT", "UNKNOWN_ARGUMENT", "WRONG_TYPE"]


def test_reference_errors(wells, tmp_path):
    out1 = str(tmp_path / "a.parquet")
    out2 = str(tmp_path / "b.parquet")
    report = validate(
        make_plan(
            {
                "id": "first",
                "operation": "clip_layer",
                "arguments": {
                    "input_path": "$second",  # FORWARD_REFERENCE
                    "mask_path": "$ghost",  # UNKNOWN_REFERENCE
                    "output_path": out1,
                },
            },
            {
                "id": "second",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": wells,
                    "distance_meters": 10,
                    "output_path": out2,
                },
            },
        )
    )
    assert sorted(codes(report)) == ["FORWARD_REFERENCE", "UNKNOWN_REFERENCE"]


def test_reference_to_step_without_output(wells, tmp_path):
    report = validate(
        make_plan(
            {"id": "look", "operation": "describe_dataset", "arguments": {"path": wells}},
            {
                "id": "buf",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": "$look",
                    "distance_meters": 10,
                    "output_path": str(tmp_path / "o.parquet"),
                },
            },
        )
    )
    assert codes(report) == ["REF_TO_NO_OUTPUT"]


def test_input_not_found(tmp_path):
    report = validate(
        make_plan(
            {
                "id": "s1",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": str(tmp_path / "nope.gpkg"),
                    "distance_meters": 10,
                    "output_path": str(tmp_path / "o.parquet"),
                },
            }
        )
    )
    assert codes(report) == ["INPUT_NOT_FOUND"]


def test_output_collision_and_overwrite(wells, tmp_path):
    out = str(tmp_path / "same.parquet")
    report = validate(
        make_plan(
            {
                "id": "a",
                "operation": "buffer_layer",
                "arguments": {"input_path": wells, "distance_meters": 1, "output_path": out},
            },
            {
                "id": "b",
                "operation": "buffer_layer",
                "arguments": {"input_path": wells, "distance_meters": 2, "output_path": out},
            },
            {
                "id": "c",
                "operation": "buffer_layer",
                "arguments": {"input_path": wells, "distance_meters": 3, "output_path": wells},
            },
        )
    )
    assert "OUTPUT_COLLISION" in codes(report)
    assert "OUTPUT_OVERWRITES_INPUT" in codes(report)


def test_output_dir_missing_and_extension_warning(wells, tmp_path):
    report = validate(
        make_plan(
            {
                "id": "s1",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": wells,
                    "distance_meters": 10,
                    "output_path": str(tmp_path / "no_such_dir" / "o.geojson"),
                },
            }
        )
    )
    assert "OUTPUT_DIR_MISSING" in codes(report)
    # Writable but not canonical: a warning steering towards GeoParquet.
    assert any(w.code == "SUSPICIOUS_OUTPUT_EXTENSION" for w in report.warnings)


def test_an_extension_no_writer_can_honour_is_an_error_not_a_warning(wells, tmp_path):
    """`.xyz` used to be a warning; a vector writer given it falls back to the
    Shapefile driver and turns the path into a directory (issue #31)."""
    report = validate(
        make_plan(
            {
                "id": "s1",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": wells,
                    "distance_meters": 10,
                    "output_path": str(tmp_path / "o.xyz"),
                },
            }
        )
    )
    assert "OUTPUT_EXTENSION_REFUSED" in codes(report)


def test_invalid_reprojection_crs(wells, tmp_path):
    report = validate(
        make_plan(
            {
                "id": "s1",
                "operation": "reproject_layer",
                "arguments": {
                    "input_path": wells,
                    "target_crs": "EPSG:notacode",
                    "output_path": str(tmp_path / "o.parquet"),
                },
            }
        )
    )
    assert codes(report) == ["INVALID_CRS"]


def test_workspace_jail(wells, tmp_path, monkeypatch):
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path / "jail"))
    (tmp_path / "jail").mkdir()
    report = validate(
        make_plan(
            {
                "id": "s1",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": wells,  # outside the jail
                    "distance_meters": 10,
                    "output_path": str(tmp_path / "jail" / "o.parquet"),
                },
            }
        )
    )
    assert codes(report) == ["PATH_OUTSIDE_WORKSPACE"]


def test_sql_preview_warning():
    report = validate(
        make_plan({"id": "q", "operation": "run_sql", "arguments": {"query": "SELECT 1"}})
    )
    assert report.valid
    assert any(w.code == "SQL_PREVIEW_ONLY" for w in report.warnings)


def test_non_local_paths_rejected_before_any_io(tmp_path):
    """UNC/vsi/URI/ADS paths must be refused syntactically (NTLM-leak surface)."""
    for bad in (
        r"\\attacker.example\share\x.gpkg",
        "/vsicurl/https://example.com/x.gpkg",
        "https://example.com/x.gpkg",
        "data.parquet:hidden_stream",
    ):
        report = validate(
            make_plan(
                {
                    "id": "s1",
                    "operation": "buffer_layer",
                    "arguments": {
                        "input_path": bad,
                        "distance_meters": 10,
                        "output_path": str(tmp_path / "o.parquet"),
                    },
                }
            )
        )
        assert codes(report) == ["NON_LOCAL_PATH"], f"{bad}: {codes(report)}"
    # outputs are covered too
    report = validate(
        make_plan(
            {
                "id": "q",
                "operation": "run_sql",
                "arguments": {"query": "SELECT 1", "output_path": "s3://bucket/x.parquet"},
            }
        )
    )
    assert codes(report) == ["NON_LOCAL_PATH"]


def test_reference_not_allowed_outside_dataset_inputs(wells, tmp_path):
    report = validate(
        make_plan(
            {
                "id": "buf",
                "operation": "buffer_layer",
                "arguments": {
                    "input_path": wells,
                    "distance_meters": 10,
                    "output_path": str(tmp_path / "a.parquet"),
                },
            },
            {
                "id": "join",
                "operation": "spatial_join",
                "arguments": {
                    "left_path": "$buf",
                    "right_path": wells,
                    "output_path": str(tmp_path / "b.parquet"),
                    "predicate": "$buf",  # not a dataset input
                },
            },
        )
    )
    assert codes(report) == ["REFERENCE_NOT_ALLOWED"]


def test_explicit_missing_engine_rejected_statically(wells, tmp_path):
    report = validate(
        make_plan(
            {
                "id": "join",
                "operation": "spatial_join",
                "arguments": {
                    "left_path": wells,
                    "right_path": wells,
                    "output_path": str(tmp_path / "j.parquet"),
                    "engine": "sedonadb",  # optional extra, not installed in CI/test env
                },
            }
        )
    )
    import importlib.util

    if importlib.util.find_spec("sedona") is None:
        assert "ENGINE_NOT_AVAILABLE" in codes(report)
    else:  # environment with sedona installed: nothing to reject
        assert "ENGINE_NOT_AVAILABLE" not in codes(report)


def test_sql_not_sandboxed_warning_only_without_workspace(tmp_path, monkeypatch):
    plan = make_plan({"id": "q", "operation": "run_sql", "arguments": {"query": "SELECT 1"}})

    monkeypatch.delenv("MAPSMITH_WORKSPACE", raising=False)
    report = validate(plan)
    assert any(w.code == "SQL_NOT_SANDBOXED" for w in report.warnings)

    ws = tmp_path / "jail"
    ws.mkdir()
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(ws))
    report = validate(plan)
    # the DuckDB connection sandbox confines SQL file access under a workspace
    assert not any(w.code == "SQL_NOT_SANDBOXED" for w in report.warnings)


def test_output_collision_uses_filesystem_identity(wells, tmp_path):
    """Two spellings of the same file must collide: './x' vs 'x' everywhere,
    and case differences on case-insensitive filesystems (Windows/macOS)."""
    import os

    out = tmp_path / "out.parquet"
    case_insensitive_fs = os.path.normcase("A") == "a"
    alias = (
        str(out).upper().replace("\\", "/")
        if case_insensitive_fs
        else f"{tmp_path}/./out.parquet"  # raw string alias; resolve() unifies it
    )
    assert alias != str(out)
    report = validate(
        make_plan(
            {
                "id": "a",
                "operation": "buffer_layer",
                "arguments": {"input_path": wells, "distance_meters": 1,
                              "output_path": str(out)},
            },
            {
                "id": "b",
                "operation": "buffer_layer",
                "arguments": {"input_path": wells, "distance_meters": 2,
                              "output_path": alias},
            },
        )
    )
    assert "OUTPUT_COLLISION" in codes(report)


# --- CRS simulation ----------------------------------------------------------------


def test_crs_simulation_through_the_chain(wells, zone, tmp_path):
    """4326 wells: buffer keeps 4326 (with UTM note), reproject flips to 32632."""
    buf = str(tmp_path / "buf.parquet")
    rep = str(tmp_path / "rep.parquet")
    report = validate(
        make_plan(
            {
                "id": "buf",
                "operation": "buffer_layer",
                "arguments": {"input_path": wells, "distance_meters": 300, "output_path": buf},
            },
            {
                "id": "rep",
                "operation": "reproject_layer",
                "arguments": {"input_path": "$buf", "target_crs": "EPSG:32632",
                              "output_path": rep},
            },
        )
    )
    assert report.valid
    assert report.simulated_outputs["buf"].crs == "EPSG:4326"
    assert report.simulated_outputs["rep"].crs == "EPSG:32632"
    assert any(n.code == "CRS_NOTE" for n in report.notes)  # geographic buffer note


def test_crs_alignment_note_on_mixed_inputs(wells, tmp_path):
    utm = gpd.read_file(wells).to_crs("EPSG:32632")
    utm_path = tmp_path / "wells_utm.parquet"
    utm.to_parquet(utm_path)
    report = validate(
        make_plan(
            {
                "id": "join",
                "operation": "spatial_join",
                "arguments": {
                    "left_path": wells,
                    "right_path": str(utm_path),
                    "output_path": str(tmp_path / "j.parquet"),
                },
            }
        )
    )
    assert report.valid
    assert any(n.code == "CRS_ALIGNMENT" for n in report.notes)


# --- execution ---------------------------------------------------------------------


def test_execute_refuses_invalid_plan(tmp_path):
    result = execute(
        make_plan({"id": "s1", "operation": "bufffer", "arguments": {}})
    )
    assert result["executed"] is False
    assert result["validation"]["errors"][0]["code"] == "UNKNOWN_OPERATION"


def test_execute_two_step_pipeline_closed_form(wells, zone, tmp_path):
    """Buffer 300 m then clip: only well 'a' survives — exactly 1 feature."""
    buf = str(tmp_path / "buf.parquet")
    final = str(tmp_path / "at_risk.parquet")
    plan = make_plan(
        {
            "id": "buf",
            "operation": "buffer_layer",
            "arguments": {"input_path": wells, "distance_meters": 300, "output_path": buf},
        },
        {
            "id": "cut",
            "operation": "clip_layer",
            "arguments": {"input_path": "$buf", "mask_path": zone, "output_path": final},
        },
        goal="wells at risk",
    )
    result = execute(plan)
    assert result["executed"] is True
    assert [s["status"] for s in result["steps"]] == ["ok", "ok"]
    assert result["steps"][1]["feature_count"] == 1
    out = gpd.read_parquet(final)
    assert len(out) == 1

    # plan manifest: written next to the last output, fingerprint matches
    manifest = json.loads((tmp_path / "at_risk.parquet.plan.json").read_text(encoding="utf-8"))
    assert manifest["plan_sha256"] == plan.sha256() == result["plan_sha256"]
    assert manifest["goal"] == "wells at risk"
    assert [s["id"] for s in manifest["steps"]] == ["buf", "cut"]
    # per-step provenance manifests exist on disk
    assert (tmp_path / "buf.parquet.provenance.json").exists()
    assert (tmp_path / "at_risk.parquet.provenance.json").exists()


def test_execute_resolves_step_references_inside_list_inputs(wells, zone, tmp_path):
    plan = make_plan(
        {"id": "first", "operation": "buffer_layer", "arguments": {
            "input_path": wells, "distance_meters": 10,
            "output_path": str(tmp_path / "first.parquet"),
        }},
        {"id": "second", "operation": "clip_layer", "arguments": {
            "input_path": zone, "mask_path": zone,
            "output_path": str(tmp_path / "second.parquet"),
        }},
        {"id": "merged", "operation": "merge_layers", "arguments": {
            "input_paths": ["$first", "$second"],
            "output_path": str(tmp_path / "merged.parquet"),
        }},
    )
    result = execute(plan)
    assert result["executed"] is True, result
    assert len(gpd.read_parquet(tmp_path / "merged.parquet")) == 3


def test_run_sql_input_paths_are_validated_as_dataset_references(wells, tmp_path):
    steps = [
        {
            "id": "people",
            "operation": "run_sql",
            "arguments": {
                "query": f"SELECT * FROM ST_Read('{wells}')",
                "input_paths": [wells],
                "output_path": str(tmp_path / "people.parquet"),
            },
            "output": {"kind": "table"},
        },
        {
            "id": "summary",
            "operation": "run_sql",
            "arguments": {
                "query": "SELECT count(*) AS n FROM read_parquet('$people')",
                "input_paths": ["$people"],
                "output_path": str(tmp_path / "summary.parquet"),
            },
            "output": {"kind": "table"},
        },
    ]
    report = validate(make_plan(*steps))
    assert report.valid, codes(report)
    result = execute(make_plan(*steps))
    assert result["executed"] is True, result
    import pyarrow.parquet as pq

    assert pq.read_table(tmp_path / "summary.parquet").column("n")[0].as_py() == 2


def test_list_inputs_participate_in_overwrite_protection(wells, tmp_path):
    steps = [
        {
            "id": "sql",
            "operation": "run_sql",
            "arguments": {
                "query": f"SELECT * FROM ST_Read('{wells}')",
                "input_paths": [wells],
                "output_path": wells,
            },
        },
        {
            "id": "merge",
            "operation": "merge_layers",
            "arguments": {"input_paths": [wells, wells], "output_path": wells},
        },
    ]
    for step in steps:
        assert "OUTPUT_OVERWRITES_INPUT" in codes(validate(make_plan(step)))


@pytest.mark.parametrize(
    "origin",
    [
        {},
        {"from_x": 0.0},
        {"from_y": 0.0},
        {"from_x": 0.0, "from_y": 0.0, "start_points_path": "starts.gpkg"},
    ],
)
def test_service_area_requires_exactly_one_origin_mode_statically(wells, tmp_path, origin):
    from mapsmith.plans.validator import validate_structure

    step = {
        "id": "area",
        "operation": "service_area",
        "arguments": {
            "network_path": wells,
            "output_path": str(tmp_path / "area.parquet"),
            "budget": 100.0,
            "tolerance": 1.0,
            **origin,
        },
        "output": {"kind": "vector", "geometry": "line"},
    }
    plan = make_plan(step)
    assert not validate_structure(plan).valid
    assert not validate(plan).valid


def test_calculate_field_composes_through_typed_plan(tmp_path):
    source = tmp_path / "values.parquet"
    gpd.GeoDataFrame(
        {"a": [7.0], "b": [2.0]}, geometry=[Point(0, 0)], crs="EPSG:4326"
    ).to_parquet(source)
    calculated = tmp_path / "calculated.parquet"
    doubled = tmp_path / "doubled.parquet"
    plan = make_plan(
        {
            "id": "calculated",
            "operation": "calculate_field",
            "arguments": {
                "input_path": str(source),
                "output_path": str(calculated),
                "field_name": "ratio",
                "expression": "a / b",
            },
            "output": {"kind": "vector", "geometry": "point", "cardinality": "same_as_input"},
        },
        {
            "id": "doubled",
            "operation": "calculate_field",
            "arguments": {
                "input_path": "$calculated",
                "output_path": str(doubled),
                "field_name": "double_ratio",
                "expression": "ratio * 2",
            },
            "output": {"kind": "vector", "geometry": "point", "cardinality": "same_as_input"},
        },
    )
    report = validate(plan)
    assert report.valid, codes(report)
    result = execute(plan)
    assert result["executed"] is True, result
    assert result["steps"][1]["field_name"] == "double_ratio"
    assert gpd.read_parquet(doubled)["double_ratio"].tolist() == [7.0]
    manifest = json.loads(Path(f"{doubled}.provenance.json").read_text(encoding="utf-8"))
    assert manifest["operation"] == "calculate_field"
    assert manifest["inputs"][0]["path"].endswith("calculated.parquet")


def test_execute_stops_at_first_failure_keeps_earlier_outputs(wells, tmp_path):
    """Step 2 fails at runtime (bad SQL): step 1 output + manifest must survive."""
    buf = str(tmp_path / "buf.parquet")
    plan = make_plan(
        {
            "id": "buf",
            "operation": "buffer_layer",
            "arguments": {"input_path": wells, "distance_meters": 50, "output_path": buf},
        },
        {
            "id": "boom",
            "operation": "run_sql",
            "arguments": {
                "query": f"SELECT nonexistent_col FROM read_parquet('{buf}')",
                "output_path": str(tmp_path / "never.parquet"),
            },
        },
    )
    result = execute(plan)
    assert result["executed"] is False
    assert result["failed_step"]["step_id"] == "boom"
    assert result["steps"][0]["status"] == "ok"
    assert (tmp_path / "buf.parquet").exists()
    assert (tmp_path / "buf.parquet.provenance.json").exists()
    # the plan manifest still records the partial run
    manifest = json.loads((tmp_path / "buf.parquet.plan.json").read_text(encoding="utf-8"))
    assert [s["status"] for s in manifest["steps"]] == ["ok", "failed"]


def test_plan_sha256_is_deterministic(wells, tmp_path):
    args = {"input_path": wells, "distance_meters": 10,
            "output_path": str(tmp_path / "o.parquet")}
    p1 = make_plan({"id": "s1", "operation": "buffer_layer", "arguments": args})
    p2 = make_plan({"id": "s1", "operation": "buffer_layer", "arguments": dict(args)})
    assert p1.sha256() == p2.sha256()
    # semantically equal numbers hash identically (300 vs 300.0)
    p3 = make_plan(
        {"id": "s1", "operation": "buffer_layer",
         "arguments": dict(args, distance_meters=10.0)}
    )
    assert p1.sha256() == p3.sha256()


def test_every_engine_flag_names_an_engine_the_dispatcher_probes():
    """A flag no probe answers for means the step is always refused.

    Seven bindings declared `engine_flag="raster"` while `available_engines()`
    had no such key, so `.get("raster")` returned None, the validator emitted
    MISSING_EXTRA, and a caller with rasterio installed was told to install
    rasterio — and the step was rejected. The message read correctly by
    accident, because the extra lookup falls back to the flag's own name, which
    is why it survived.

    This is one line of comparison and it makes that class impossible: a flag is
    a claim that something probes it.
    """
    from mapsmith.engines.dispatch import available_engines

    probed = set(available_engines())
    declared = {
        binding.engine_flag
        for binding in BINDINGS.values()
        if binding.engine_flag
    }
    assert declared <= probed, (
        f"these engine flags are declared by a binding and probed by nothing: "
        f"{sorted(declared - probed)}. Every operation with one is permanently "
        f"unplannable. Probed: {sorted(probed)}."
    )


def test_no_operation_that_reads_a_raster_is_declared_core():
    """`least_cost_path` shipped as core and imported rasterio at runtime.

    rasterio is in the `[raster]` extra, so on a plain `pip install mapsmith`
    the validator called the plan runnable and the operation then raised a bare
    ModuleNotFoundError — where the project's own convention is that a missing
    extra gives a sentence naming what to install. The validator can only give
    that sentence if the binding says which engine it needs.
    """
    reads_a_raster = {
        entry["name"]
        for entry in catalog.OPERATIONS
        if entry.get("status") == "available"
        and "raster" in (entry.get("applicability", {}).get("inputs") or [])
    }
    assert reads_a_raster, "no available operation declares a raster input"
    core_but_reads_a_raster = sorted(
        name
        for name in reads_a_raster
        if name in BINDINGS and not BINDINGS[name].engine_flag
    )
    assert not core_but_reads_a_raster, (
        f"these read a raster and declare no engine: {core_but_reads_a_raster}. "
        "Nothing but the import error will tell a caller what is missing."
    )


@pytest.mark.parametrize("suffix", [".plan.json", ".provenance.json", ".failed.provenance.json"])
def test_an_output_cannot_collide_with_an_audit_sidecar(wells, tmp_path, suffix):
    first = tmp_path / f"final.parquet{suffix}"
    plan = make_plan(
        {
            "id": "first", "operation": "buffer_layer",
            "arguments": {
                "input_path": wells, "distance_meters": 10, "output_path": str(first),
            },
        },
        {
            "id": "second", "operation": "buffer_layer",
            "arguments": {
                "input_path": "$first", "distance_meters": 5,
                "output_path": str(tmp_path / "final.parquet"),
            },
        },
    )
    result = execute(plan)

    assert result["executed"] is False
    assert result["validation"]["errors"][0]["code"] == "OUTPUT_COLLISION"
    assert not first.exists()


@pytest.mark.parametrize("suffix", [".plan.json", ".provenance.json", ".failed.provenance.json"])
def test_an_output_cannot_overwrite_an_input_audit_sidecar(wells, tmp_path, suffix):
    sidecar = Path(f"{wells}{suffix}")
    sidecar.write_text("ORIGINAL INPUT AUDIT", encoding="utf-8")
    plan = make_plan({
        "id": "step", "operation": "buffer_layer",
        "arguments": {
            "input_path": wells, "distance_meters": 10, "output_path": str(sidecar),
        },
    })

    result = execute(plan)

    assert result["executed"] is False
    assert "OUTPUT_OVERWRITES_INPUT" in [item["code"] for item in result["validation"]["errors"]]
    assert sidecar.read_text(encoding="utf-8") == "ORIGINAL INPUT AUDIT"


@pytest.mark.parametrize("error_type", [ValueError, TypeError, RuntimeError])
def test_unexpected_engine_failure_is_publicly_generic_but_audited(
    wells, tmp_path, monkeypatch, error_type
):
    sentinel = f"C:/private/{error_type.__name__}-plan-sentinel"

    def fail(**kwargs):
        raise error_type(sentinel)

    binding = dataclasses.replace(BINDINGS["buffer_layer"], loader=lambda: fail)
    monkeypatch.setitem(BINDINGS, "buffer_layer", binding)
    output = tmp_path / "failed.parquet"
    plan = make_plan(
        {
            "id": "buffer",
            "operation": "buffer_layer",
            "arguments": {
                "input_path": wells,
                "distance_meters": 10,
                "output_path": str(output),
            },
        }
    )

    result = execute(plan)

    assert result["executed"] is False
    assert sentinel not in json.dumps(result)
    assert "operation failed" in result["failed_step"]["error"]
    manifest = Path(result["plan_manifest"]).read_text(encoding="utf-8")
    assert sentinel in manifest
