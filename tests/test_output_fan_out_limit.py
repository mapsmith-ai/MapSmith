"""What an operation writes is limited too: join fan-out and the sum of a merge's inputs.

The input limit is per input, and two loopholes sat past it. A spatial join of
two ordinary layers can produce a row for every pair that matches — 1000 points
against 1000 overlapping zones is a million rows out of two files that each
passed the limit with room — and `merge_layers` held all of its inputs at once,
so layers that pass one at a time could exceed the budget together. On top of
both, the read-back that verifies an output was exempt from the cost check, so
a fanned-out output was verified by reading it whole whatever it weighed.

The rule now: a join counts its matches before writing and refuses a result it
could not afford to read back; a merge is refused when its inputs are only
affordable one at a time; and the read-back asks the same question of an output
as of an input. What a refusal leaves behind depends on where it happens:
before the write, nothing — after it, the file and a manifest that records the
operation raised.
"""

from __future__ import annotations

import math
from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import Point, Polygon

from mapsmith import limits, readers

CRS = "EPSG:32632"


def _points(path: Path, rows: int, *, seed: int = 7) -> str:
    """`rows` distinct points inside a 100 m square."""
    rng = np.random.default_rng(seed)
    frame = gpd.GeoDataFrame(
        {"value": rng.random(rows)},
        geometry=gpd.points_from_xy(
            rng.uniform(500000.0, 500100.0, rows), rng.uniform(4649000.0, 4649100.0, rows)
        ),
        crs=CRS,
    )
    frame.to_parquet(path)
    return str(path)


def _covering_squares(path: Path, rows: int) -> str:
    """`rows` copies of one square that covers the whole point field."""
    square = Polygon(
        [(499999.0, 4648999.0), (500101.0, 4648999.0), (500101.0, 4649101.0), (499999.0, 4649101.0)]
    )
    frame = gpd.GeoDataFrame(
        {"kind": ["zone"] * rows},
        geometry=[square] * rows,
        crs=CRS,
    )
    frame.to_parquet(path)
    return str(path)


def _repeated_points(path: Path, rows: int) -> str:
    """`rows` identical points with identical attributes: kilobytes on disk."""
    frame = gpd.GeoDataFrame(
        {"value": [12.5] * rows, "name": ["one station"] * rows},
        geometry=[Point(500000.0, 4649776.0)] * rows,
        crs=CRS,
    )
    frame.to_parquet(path, compression="zstd")
    return str(path)


def test_an_output_that_would_cost_more_to_read_back_than_allowed_is_refused(monkeypatch):
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    # 1000 ordinary rows: under the allowance the inputs' size entitles the call to.
    limits.refuse_too_costly_a_write(1000, 100 * 1000, 100_000, "out.parquet", "spatial_join")
    with pytest.raises(ValueError, match=r"spatial_join would write about 1,000,000 rows"):
        limits.refuse_too_costly_a_write(1_000_000, 0, 100_000, "out.parquet", "spatial_join")


def test_inputs_that_pass_alone_can_be_refused_together(monkeypatch):
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    limits.refuse_too_costly_a_hold([(300_000, 1_000)] * 3, "merge_layers")
    with pytest.raises(ValueError, match=r"merge_layers holds all its 4 inputs at once") as refusal:
        limits.refuse_too_costly_a_hold([(300_000, 1_000)] * 4, "merge_layers")
    assert limits.MAX_INPUT_MEMORY_ENV in str(refusal.value)


def test_a_duckdb_join_that_fans_out_past_the_limit_writes_nothing(monkeypatch, tmp_path):
    """1000 points against 1000 zones that all cover them is a million rows out
    of two files that pass the input limit with room."""
    pytest.importorskip("duckdb")
    from mapsmith.engines import duckdb_engine

    left = _points(tmp_path / "left.parquet", 1000)
    right = _covering_squares(tmp_path / "right.parquet", 1000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "2000000")
    # The premise, or the test is about nothing: both inputs pass on their own.
    assert len(readers.read_vector(left)) == 1000
    assert len(readers.read_vector(right)) == 1000

    out = tmp_path / "out.parquet"
    with pytest.raises(ValueError, match=r"spatial_join would write about 1,000,000 rows") as refusal:
        duckdb_engine.spatial_join(left, right, str(out))
    assert limits.MAX_INPUT_MEMORY_ENV in str(refusal.value)
    assert not out.exists()
    assert not Path(f"{out}.provenance.json").exists()


def test_a_duckdb_join_inside_the_limit_is_written_and_verified(monkeypatch, tmp_path):
    pytest.importorskip("duckdb")
    from mapsmith.engines import duckdb_engine

    left = _points(tmp_path / "left.parquet", 10, seed=3)
    right = _covering_squares(tmp_path / "right.parquet", 10)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    out = tmp_path / "out.parquet"
    result = duckdb_engine.spatial_join(left, right, str(out))
    assert result["feature_count"] == 100
    assert result["verified"] is True


def test_a_geopandas_join_that_fans_out_past_the_limit_writes_nothing(monkeypatch, tmp_path):
    from mapsmith.engines import vector

    left = _points(tmp_path / "left.parquet", 1000)
    right = _covering_squares(tmp_path / "right.parquet", 1000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "2000000")
    out = tmp_path / "out.parquet"
    # The count stopped past the allowance, so the message is honest about
    # holding a lower bound: "at least", not "about".
    with pytest.raises(ValueError, match=r"spatial_join would write at least 1,000,000 rows") as refusal:
        vector.spatial_join(left, right, str(out))
    assert limits.MAX_INPUT_MEMORY_ENV in str(refusal.value)
    assert not out.exists()
    assert not Path(f"{out}.provenance.json").exists()


def test_a_sedona_join_that_fans_out_past_the_limit_writes_nothing(monkeypatch, tmp_path):
    pytest.importorskip("sedona.db")
    from mapsmith.engines import sedona_engine

    left = _points(tmp_path / "left.parquet", 1000)
    right = _covering_squares(tmp_path / "right.parquet", 1000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "2000000")
    out = tmp_path / "out.parquet"
    with pytest.raises(ValueError, match=r"spatial_join would write about 1,000,000 rows"):
        sedona_engine.spatial_join(left, right, str(out))
    assert not out.exists()


def test_the_match_count_is_the_row_count_of_the_join_it_stands_for(tmp_path):
    """Counted through the spatial index, the estimate of the join's size has to
    be its size exactly — a wrong direction of `within` and an `intersects`
    counted on the wrong side both show here."""
    from mapsmith.engines import vector

    square_a = Polygon(
        [(499990.0, 4648990.0), (500010.0, 4648990.0), (500010.0, 4649010.0), (499990.0, 4649010.0)]
    )
    square_b = Polygon(
        [(500090.0, 4649090.0), (500110.0, 4649090.0), (500110.0, 4649110.0), (500090.0, 4649110.0)]
    )
    points = gpd.GeoDataFrame(
        geometry=[Point(500000.0 + i, 4649000.0 + i) for i in range(5)]
        + [Point(500100.0 + i, 4649100.0 + i) for i in range(5)]
        + [Point(501000.0 + i, 4650000.0 + i) for i in range(5)],
        crs=CRS,
    )
    zones = gpd.GeoDataFrame(geometry=[square_a, square_a, square_b], crs=CRS)
    for predicate, expected in (("intersects", 15), ("within", 15), ("contains", 0)):
        assert vector._match_count(points, zones, predicate) == expected
        assert len(gpd.sjoin(points, zones, predicate=predicate, how="inner")) == expected
    # And the same from the other side: zones contain the points.
    assert vector._match_count(zones, points, "contains") == 15
    assert len(gpd.sjoin(zones, points, predicate="contains", how="inner")) == 15


def test_merge_refuses_inputs_whose_reads_are_only_affordable_one_at_a_time(monkeypatch, tmp_path):
    from mapsmith.engines import vector

    paths = [_repeated_points(tmp_path / f"same{i}.parquet", 1000) for i in range(4)]
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    # The premise: each input passes the limit on its own.
    for path in paths:
        assert len(readers.read_vector(path)) == 1000

    out = tmp_path / "merged.parquet"
    with pytest.raises(ValueError, match=r"merge_layers holds all its 4 inputs at once") as refusal:
        vector.merge(paths, str(out))
    assert limits.MAX_INPUT_MEMORY_ENV in str(refusal.value)
    assert not out.exists()

    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "10000000")
    result = vector.merge(paths, str(out))
    assert result["feature_count"] == 4000


def test_verification_refuses_to_read_back_an_output_it_cannot_afford(monkeypatch, tmp_path):
    """The backstop for every path that writes without a pre-count: the
    read-back that verifies an output asks the same question as any other read."""
    from mapsmith import verify

    path = _repeated_points(tmp_path / "output.parquet", 5000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    with pytest.raises(ValueError, match=limits.MAX_INPUT_MEMORY_ENV):
        verify.verify_vector_output(path)


def test_an_honest_output_is_read_back_and_verified_at_the_same_budget(monkeypatch, tmp_path):
    from mapsmith import verify

    path = _points(tmp_path / "output.parquet", 100)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    checks = verify.verify_vector_output(path)
    assert all(check.passed for check in checks if check.critical)


def test_a_join_whose_output_outgrows_the_estimate_keeps_its_audit_trail(monkeypatch, tmp_path):
    """The pre-count estimates per-row costs as averages, and an average can
    lie: one huge polygon among small ones prices every row like the mean. The
    backstop catches what the pre-count underpriced, and what remains on disk
    is the output itself plus a manifest that says the operation raised."""
    pytest.importorskip("duckdb")
    from mapsmith.engines import duckdb_engine

    centre = (500050.0, 4649050.0)
    ring = [
        (centre[0] + 500.0 * math.cos(a), centre[1] + 500.0 * math.sin(a))
        for a in np.linspace(0, 2 * np.pi, 2001)[:-1]
    ]
    big = Polygon(ring)
    small = [
        Polygon([(600000.0 + i * 100, 4700000.0), (600010.0 + i * 100, 4700000.0),
                 (600010.0 + i * 100, 4700010.0), (600000.0 + i * 100, 4700010.0)])
        for i in range(49)
    ]
    left = tmp_path / "left.parquet"
    gpd.GeoDataFrame({"kind": ["zone"] * 50}, geometry=[big, *small], crs=CRS).to_parquet(left)
    right = _points(tmp_path / "right.parquet", 2000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "20000000")

    out = tmp_path / "out.parquet"
    with pytest.raises(ValueError, match=limits.MAX_INPUT_MEMORY_ENV):
        duckdb_engine.spatial_join(str(left), right, str(out))
    assert out.exists()
    manifest = Path(f"{out}.provenance.json")
    assert manifest.exists()
    assert "operation_completed" in manifest.read_text(encoding="utf-8")


def test_a_format_that_hides_its_row_count_is_counted_for_real(tmp_path):
    """GML's driver answers features=-1 to a cheap `read_info`: counting costs
    a scan. That answer used to become a row count of minus one, and a minus
    priced every output row NEGATIVELY — the join's pre-count compared a
    negative estimate against the allowance and never refused (security audit,
    2026-12). The count is forced now: one scan, bounded by the file's size."""
    import pyogrio

    path = tmp_path / "three.gml"
    frame = gpd.GeoDataFrame(
        {"v": [1.0, 2.0, 3.0]},
        geometry=[Point(500000.0 + i, 4649000.0 + i) for i in range(3)],
        crs=CRS,
    )
    pyogrio.write_dataframe(frame, path)
    value, _, disk = readers.estimated_row_bytes(str(path))
    assert disk > 0
    # Priced as three real rows of this file — never zero, never negative.
    assert value == pytest.approx(disk / (limits.INPUT_MEMORY_PER_VALUE_BYTE * 3))


def test_a_row_count_that_stays_unknown_is_refused_not_priced(monkeypatch, tmp_path):
    """If the count stays unknown after forcing it, the join cannot price its
    fan-out, and the answer is a refusal that names the honest alternative —
    never a zero price, which is the same hole with a rounder number."""
    path = tmp_path / "layer.geojson"
    gpd.GeoDataFrame(geometry=[Point(500000.0, 4649000.0)], crs=CRS).to_file(path)
    import pyogrio

    monkeypatch.setattr(pyogrio, "read_info", lambda *a, **k: {"features": -1})
    with pytest.raises(ValueError, match=r"cannot be priced|cannot be sized|geopandas"):
        readers.estimated_row_bytes(str(path))


def test_a_driver_that_fails_to_count_prices_zero_and_defers_to_the_read_back(
    monkeypatch, tmp_path
):
    """Documented decision (security audit, 2026-12): if `read_info` raises even
    with the count forced, the join prices the per-row cost at zero rather than
    refuse a format it may well be able to read — the pre-count then holds only
    the rows' base cost, and the read-back backstop after the write is the net
    for the values it never priced. What the fallback must never produce is a
    NEGATIVE price, which is why the bytes on disk still come back."""
    path = tmp_path / "layer.geojson"
    gpd.GeoDataFrame(geometry=[Point(500000.0, 4649000.0)], crs=CRS).to_file(path)
    import pyogrio

    def _fail(*args, **kwargs):
        raise RuntimeError("driver cannot count")

    monkeypatch.setattr(pyogrio, "read_info", _fail)
    value, numbers, disk = readers.estimated_row_bytes(str(path))
    assert value == 0.0 and numbers == 0.0
    assert disk > 0


def test_the_write_price_refuses_an_impossible_estimate(monkeypatch):
    """The pre-count's last line of defence: whatever the pricing above it
    computes, a negative or infinite estimate is not a price, and refusing it
    is cheaper than writing blind (security audit, 2026-12)."""
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "2000000000")
    for rows, values, numbers in (
        (1000, -1.0, 0.0),
        (1000, float("inf"), 0.0),
        (-3, 0.0, 0.0),
        (1000, 0.0, -2.0),
    ):
        with pytest.raises(ValueError, match="cannot be priced"):
            limits.refuse_too_costly_a_write(
                rows, values, 100_000, "out.parquet", "spatial_join", number_bytes=numbers
            )


def test_a_sedona_join_refused_at_read_back_keeps_its_audit_trail(monkeypatch, tmp_path):
    """Same skewed case as the DuckDB audit-trail test: Sedona wrote its
    manifest AFTER the verification, so a refusal at read-back left the output
    on disk with nothing beside it (security audit, 2026-12)."""
    pytest.importorskip("sedona.db")
    from mapsmith.engines import sedona_engine

    centre = (500050.0, 4649050.0)
    ring = [
        (centre[0] + 500.0 * math.cos(a), centre[1] + 500.0 * math.sin(a))
        for a in np.linspace(0, 2 * np.pi, 2001)[:-1]
    ]
    big = Polygon(ring)
    small = [
        Polygon([(600000.0 + i * 100, 4700000.0), (600010.0 + i * 100, 4700000.0),
                 (600010.0 + i * 100, 4700010.0), (600000.0 + i * 100, 4700010.0)])
        for i in range(49)
    ]
    left = tmp_path / "left.parquet"
    gpd.GeoDataFrame({"kind": ["zone"] * 50}, geometry=[big, *small], crs=CRS).to_parquet(left)
    right = _points(tmp_path / "right.parquet", 2000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "20000000")

    out = tmp_path / "out.parquet"
    with pytest.raises(ValueError, match=limits.MAX_INPUT_MEMORY_ENV):
        sedona_engine.spatial_join(str(left), right, str(out))
    assert out.exists()
    manifest = Path(f"{out}.provenance.json")
    assert manifest.exists()
    assert "operation_completed" in manifest.read_text(encoding="utf-8")


def test_run_sql_cannot_write_an_output_the_server_cannot_read_back(monkeypatch, tmp_path):
    """run_sql is opaque to static analysis, so it has no pre-count: its output
    is priced where it first exists, after the COPY, and the refusal lands in
    the manifest like any other writer's (security audit, 2026-12)."""
    pytest.importorskip("duckdb")
    from mapsmith.engines import duckdb_engine

    source = _repeated_points(tmp_path / "same.parquet", 5000)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    out = tmp_path / "out.parquet"
    query = f"SELECT * FROM read_parquet('{source.replace('\\', '/')}')"
    with pytest.raises(ValueError, match=limits.MAX_INPUT_MEMORY_ENV):
        duckdb_engine.run_sql(query, output_path=str(out))
    assert out.exists()
    manifest = Path(f"{out}.provenance.json")
    assert manifest.exists()
    assert "operation_completed" in manifest.read_text(encoding="utf-8")


def test_run_sql_inside_the_limit_writes_and_verifies(monkeypatch, tmp_path):
    pytest.importorskip("duckdb")
    from mapsmith.engines import duckdb_engine

    source = _points(tmp_path / "points.parquet", 100)
    monkeypatch.setenv(limits.MAX_INPUT_MEMORY_ENV, "1000000")
    out = tmp_path / "out.parquet"
    query = f"SELECT * FROM read_parquet('{source.replace('\\', '/')}')"
    result = duckdb_engine.run_sql(query, output_path=str(out))
    assert result["row_count"] == 100
    assert Path(f"{out}.provenance.json").exists()


def test_bytes_the_dataset_reader_never_opens_earn_no_allowance(tmp_path):
    """A Parquet dataset's reader skips members prefixed with `_` or `.`, but
    `bytes_on_disk` summed the whole directory: a payload in `_ignored/` earned
    allowance it never pays for, and took a refused join back under the limit
    (geo-review, 2026-12). The bytes counted are the bytes the reader opens."""
    dataset = tmp_path / "layer.parquet"
    dataset.mkdir()
    frame = gpd.GeoDataFrame(
        {"v": [1.0]}, geometry=[Point(500000.0, 4649000.0)], crs=CRS
    )
    frame.to_parquet(dataset / "part-0.parquet")
    ignored = dataset / "_ignored"
    ignored.mkdir()
    (ignored / "junk.bin").write_bytes(b"\0" * 1_000_000)
    assert readers.bytes_on_disk(str(dataset)) == readers.bytes_on_disk(
        str(dataset / "part-0.parquet")
    )


def test_a_directory_that_is_not_a_parquet_dataset_is_counted_whole(tmp_path):
    """The fallback for a directory no dataset reader recognises: every member
    the reader would not skip counts — and the `_`-prefixed ones still do not,
    because a fallback that reintroduced them would reopen the hole it exists
    to close (geo-review, 2026-12)."""
    folder = tmp_path / "layer_files"
    folder.mkdir()
    (folder / "a.bin").write_bytes(b"\0" * 1000)
    (folder / "b.bin").write_bytes(b"\0" * 2000)
    ignored = folder / "_ignored"
    ignored.mkdir()
    (ignored / "junk.bin").write_bytes(b"\0" * 4000)
    import pyarrow.dataset as ds

    # `ds.dataset(...).files` enumerates members without checking they are
    # Parquet, so the fallback is exercised by forcing the resolution to fail.
    real_dataset = ds.dataset

    def _failing_dataset(*args, **kwargs):
        raise RuntimeError("not a dataset")

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(ds, "dataset", _failing_dataset)
        assert readers.bytes_on_disk(str(folder)) == 3000
    finally:
        monkeypatch.undo()
    assert real_dataset is not None  # the patch is gone with the fallback


def test_the_match_count_bounds_the_pairs_one_query_may_hold(monkeypatch):
    """Bounding the geometries asked bounds nothing on its own: a batch asked
    against a dense index returns a pair for every geometry the index holds —
    1024 against a million is a billion pairs in ONE query (geo-review,
    2026-12). The batch shrinks with the indexed side, down to one geometry,
    so one query's pairs stay bounded too."""
    from mapsmith.engines import vector

    monkeypatch.setattr(vector, "_MATCH_COUNT_MAX_PAIRS", 1000)
    polys = gpd.GeoDataFrame(
        geometry=[Polygon([(500000.0, 4649000.0), (500100.0, 4649000.0),
                           (500100.0, 4649100.0), (500000.0, 4649100.0)])] * 200,
        crs=CRS,
    )
    points = gpd.GeoDataFrame(
        geometry=[Point(500010.0 + i, 4649010.0) for i in range(60)], crs=CRS
    )
    # batch = 1000 pairs // 200 indexed = 5 geometries a query: the first
    # query's 1000 pairs are already past the allowance, and the count stops
    # there instead of materialising all 12 000.
    stopped = vector._match_count(points, polys, "intersects", stop_above=10)
    assert stopped == 1000


def test_the_count_threshold_never_passes_where_the_exact_price_would_refuse():
    """The refusal prices `int(rows * per-unit)` while the threshold divides
    the untruncated rate: at the boundary a partial count could pass where the
    exact price refuses (geo-review's counterexample: allowance 2020, 10.5
    value bytes a row, 11 rows priced at exactly 2020). The threshold is set
    one truncation margin past the allowance, so `count > stop` always
    refuses."""
    from mapsmith.engines import vector

    for allowance, value_per_row, number_per_row in (
        (2020, 10.5, 0.0),
        (2020, 0.0, 3.7),
        (10_000_000, 515.25, 40.5),
        (1, 0.0, 0.0),
    ):
        stop = vector._match_stop_above(allowance, value_per_row, number_per_row)
        estimate = limits.estimated_read_memory(
            stop + 1, int((stop + 1) * value_per_row), int((stop + 1) * number_per_row)
        )
        assert estimate > allowance


def test_the_match_count_is_batched_and_stops_past_the_allowance(monkeypatch):
    """The pre-count used to ask the spatial index for every pair at once —
    two int64 per match, so a full cross-match could end the process before
    the refusal it exists to reach (geo-review, 2026-12). It counts in batches
    now, stops once the count is past the allowance, and still answers exactly
    when it is under."""
    from mapsmith.engines import vector

    monkeypatch.setattr(vector, "_MATCH_COUNT_BATCH", 7)
    polys = gpd.GeoDataFrame(
        geometry=[Polygon([(500000.0, 4649000.0), (500100.0, 4649000.0),
                           (500100.0, 4649100.0), (500000.0, 4649100.0)])] * 50,
        crs=CRS,
    )
    points = gpd.GeoDataFrame(
        geometry=[Point(500010.0 + i, 4649010.0) for i in range(50)], crs=CRS
    )
    for predicate, left, right in (
        ("intersects", points, polys),
        ("within", points, polys),
        ("contains", polys, points),
    ):
        exact = len(gpd.sjoin(left, right, predicate=predicate, how="inner"))
        assert exact == 2500
        assert vector._match_count(left, right, predicate) == exact
    # Past the allowance the count stops at the first batch over it: 350 pairs
    # counted, not 2500 materialised.
    stopped = vector._match_count(points, polys, "intersects", stop_above=10)
    assert 10 < stopped < 2500


def test_the_row_price_measures_geometries_in_batches(monkeypatch):
    """`to_wkb()` on the whole column held a WKB copy of every geometry at
    once, in the check that exists to protect memory (geo-review, 2026-12).
    Measured in batches now, with the same total."""
    from mapsmith.engines import vector

    monkeypatch.setattr(vector, "_WKB_MEASURE_BATCH", 2)
    frame = gpd.GeoDataFrame(
        {"name": ["a", "b", "c", "d", "e"]},
        geometry=[
            Polygon([(500000.0 + i, 4649000.0), (500100.0 + i, 4649000.0),
                     (500050.0 + i, 4649100.0 + i * 10)])
            for i in range(5)
        ],
        crs=CRS,
    )
    value, _ = vector._frame_row_bytes(frame, include_geometry=True)
    geometry_wkb = int(frame.geometry.to_wkb().str.len().sum())
    names = int(frame["name"].memory_usage(index=False, deep=True))
    assert value == pytest.approx((geometry_wkb + names) / 5)
