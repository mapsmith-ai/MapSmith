"""Regression tests for the independent durable-job review."""

import json
import os
import subprocess
import uuid
from dataclasses import asdict

import pytest

from mapsmith import server
from mapsmith.errors import DomainValueError
from mapsmith.jobs import job
from mapsmith.jobs.models import Claim, EnqueueRequest, JobError, JobState, TerminalOutcome
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import enqueue, request_cancel, require_durable_config
from mapsmith.jobs.store import claim, finish, schedule_retry
from mapsmith.plans import Plan


def _arguments(workspace, name="out.parquet"):
    source = workspace / "input.parquet"
    if not source.exists():
        import geopandas as gpd
        from shapely.geometry import Point

        gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:4326").to_parquet(source)
    return {
        "input_path": str(source),
        "distance_meters": 10,
        "output_path": str(workspace / name),
    }


def _durable(postgres_url, workspace, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.setenv("MAPSMITH_DURABLE_JOBS", "1")
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(workspace))
    migrate(postgres_url)


def test_missing_postgres_extra_has_actionable_guidance(monkeypatch):
    import builtins

    original = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "psycopg" or name.startswith("psycopg."):
            raise ImportError("psycopg is absent")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    from mapsmith.errors import DomainImportError
    from mapsmith.jobs.db import load_psycopg

    with pytest.raises(DomainImportError, match=r"mapsmith\[postgres\]"):
        load_psycopg()


def test_current_version_never_creates_the_migration_table():
    from mapsmith.jobs import schema

    class ReadOnlyConnection:
        def execute(self, query, *args):
            assert "CREATE TABLE" not in query
            return [(schema._CURRENT.version, schema._CURRENT.checksum)]

    assert schema.current_version(ReadOnlyConnection()) == schema._CURRENT


def test_same_basenames_have_distinct_staging_paths(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    outputs = [tmp_path / "a" / "same.parquet", tmp_path / "b" / "same.parquet"]
    request = EnqueueRequest(
        namespace="test",
        operation="execute_plan",
        request={"plan": {"steps": []}},
        idempotency_key="same-basename",
        workspace=str(tmp_path),
        output_paths=[str(path) for path in outputs],
        created_with_version="0.16.0",
    )
    accepted = enqueue(request)
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        rows = conn.execute(
            "SELECT final_path, staged_path FROM mapsmith_job_outputs WHERE job_id=%s AND kind='output'",
            (accepted.job_id,),
        ).fetchall()
    staged = [row[1] for row in rows]
    assert len(set(staged)) == 2


def test_linked_control_root_is_refused_before_acceptance(postgres_url, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    external = tmp_path / "external"
    workspace.mkdir()
    external.mkdir()
    link = workspace / ".mapsmith"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(external)], check=True)
    else:
        link.symlink_to(external, target_is_directory=True)
    _durable(postgres_url, workspace, monkeypatch)

    with pytest.raises(JobError) as refused:
        server.run_operation(
            "buffer_layer", _arguments(workspace), execution_mode="async", idempotency_key="linked"
        )
    assert refused.value.code == "CONTROL_ROOT_UNSAFE"
    assert not external.exists() or not list(external.iterdir())
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute("SELECT count(*) FROM mapsmith_jobs").fetchone()[0] == 0


def test_legacy_synchronous_row_is_never_claimable(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.delenv("MAPSMITH_DURABLE_JOBS", raising=False)
    migrate(postgres_url)
    with job("buffer_layer", {}):
        assert claim(uuid.uuid4(), 60) is None


def test_terminal_job_cannot_be_retried_by_a_stale_worker(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    accepted = server.run_operation(
        "buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="terminal"
    )
    claimed = claim(uuid.uuid4(), 60)
    assert claimed is not None
    finish(claimed, TerminalOutcome(JobState.SUCCEEDED, result={"ran": True}))

    unchanged = schedule_retry(claimed, "stale crash", 0)
    assert str(unchanged.job_id) == accepted["job_id"]
    assert unchanged.status is JobState.SUCCEEDED


def test_queued_cancellation_releases_unused_output(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    arguments = _arguments(tmp_path)
    accepted = server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="cancel-first"
    )
    request_cancel(require_durable_config(tmp_path), accepted["job_id"])

    reused = server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="cancel-second"
    )
    assert reused["job_id"] != accepted["job_id"]
    assert reused["status"] == "queued"


def test_synchronous_failure_releases_unused_output(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    output = tmp_path / "out.parquet"
    with pytest.raises(DomainValueError), job(
        "buffer_layer", {}, output_paths=[str(output)], workspace_path=str(tmp_path)
    ):
        raise DomainValueError("controlled synchronous failure")

    accepted = server.run_operation(
        "buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="after-failure"
    )
    assert accepted["status"] == "queued"


def test_normal_failed_sync_result_releases_output(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    output = tmp_path / "out.parquet"
    with job("buffer_layer", {}, output_paths=[str(output)], workspace_path=str(tmp_path)) as (
        job_id,
        result,
    ):
        result.update({"executed": False, "reason": "validation failed"})

    import psycopg

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute(
            "SELECT status FROM mapsmith_jobs WHERE id=%s", (job_id,)
        ).fetchone()[0] == "failed"
        assert conn.execute(
            "SELECT state FROM mapsmith_job_outputs WHERE job_id=%s", (job_id,)
        ).fetchone()[0] == "released"
    accepted = server.run_operation(
        "buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="after-normal-failure"
    )
    assert accepted["status"] == "queued"


def test_replay_after_input_removal_does_not_revalidate(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    arguments = _arguments(tmp_path)
    accepted = server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="replay"
    )
    (tmp_path / "input.parquet").unlink()

    replay = server.run_operation(
        "buffer_layer", arguments, execution_mode="async", idempotency_key="replay"
    )
    assert replay["job_id"] == accepted["job_id"]


def test_existing_shapefile_member_is_refused_before_acceptance(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    (tmp_path / "out.dbf").write_bytes(b"existing attributes")

    with pytest.raises(JobError) as refused:
        server.run_operation(
            "buffer_layer", _arguments(tmp_path, "out.shp"), execution_mode="async", idempotency_key="shp"
        )
    assert refused.value.code == "OUTPUT_EXISTS"
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute("SELECT count(*) FROM mapsmith_jobs").fetchone()[0] == 0


def test_private_request_payload_never_enters_the_public_job_view(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)
    plan = {
        "goal": "password=private-marker",
        "steps": [{"id": "buffered", "operation": "buffer_layer", "arguments": _arguments(tmp_path)}],
    }
    accepted = server.execute_plan(
        Plan.model_validate(plan), execution_mode="async", idempotency_key="private-payload"
    )
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        stored = conn.execute(
            "SELECT request::text FROM mapsmith_jobs WHERE id=%s", (accepted["job_id"],)
        ).fetchone()[0]
    assert "private-marker" in stored
    public = json.dumps(server.manage_job("get", accepted["job_id"]))
    assert "private-marker" not in public
    assert "password" not in public


def test_unsupported_hard_links_are_refused_before_creating_a_job(postgres_url, tmp_path, monkeypatch):
    _durable(postgres_url, tmp_path, monkeypatch)

    def unsupported(source, destination):
        raise OSError("unsupported hard links")

    monkeypatch.setattr(os, "link", unsupported)
    with pytest.raises(JobError) as refused:
        server.run_operation(
            "buffer_layer", _arguments(tmp_path), execution_mode="async", idempotency_key="links"
        )
    assert refused.value.code == "DURABLE_FILESYSTEM_UNSUPPORTED"
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        assert conn.execute("SELECT count(*) FROM mapsmith_jobs").fetchone()[0] == 0


def test_control_root_is_not_readable_through_run_sql(tmp_path, monkeypatch):
    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    private = tmp_path / ".mapsmith" / "jobs" / "job" / "diagnostics.txt"
    private.parent.mkdir(parents=True)
    private.write_text("private marker", encoding="utf-8")

    with pytest.raises(DomainValueError, match="control"):
        server.run_sql(f"SELECT content FROM read_text('{private}')")


def test_private_attempt_diagnostics_are_redacted_before_persistence(tmp_path, monkeypatch):
    from mapsmith.jobs import attempt

    monkeypatch.setenv("MAPSMITH_WORKSPACE", str(tmp_path))
    claimed = Claim(
        job_id=uuid.uuid4(),
        namespace="test",
        worker_id=uuid.uuid4(),
        lease_token=1,
        lease_seconds=60,
        attempt=1,
        operation="buffer_layer",
        request={},
        workspace=str(tmp_path),
        request_version=1,
    )
    spec = tmp_path / "attempt.json"
    spec.write_text(json.dumps({"claim": asdict(claimed)}, default=str), encoding="utf-8")

    def fail(claim, context):
        raise DomainValueError("password=private-marker")

    monkeypatch.setattr(attempt, "execute_request", fail)
    with pytest.raises(DomainValueError):
        attempt.run_attempt(str(spec))
    diagnostics = (tmp_path / "diagnostics.txt").read_text(encoding="utf-8")
    assert "private-marker" not in diagnostics
    assert "<redacted>" in diagnostics
