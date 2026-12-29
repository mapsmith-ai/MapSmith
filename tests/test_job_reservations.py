"""Create-only output reservations shared by durable MapSmith processes."""

import os

import pytest

from mapsmith.jobs.artifacts import canonical_dataset_path
from mapsmith.jobs.models import EnqueueRequest
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import JobError, enqueue


def _request(workspace, key="client-1", name="out.parquet"):
    output = workspace / name
    return EnqueueRequest(
        namespace="test",
        operation="buffer_layer",
        request={"input_path": str(workspace / "input.parquet"), "output_path": str(output)},
        idempotency_key=key,
        workspace=str(workspace),
        output_paths=[str(output)],
        created_with_version="0.16.0",
    )


@pytest.mark.parametrize("name", ["out.parquet", "out.parquet.provenance.json"])
def test_existing_output_or_sidecar_is_never_overwritten(postgres_url, tmp_path, monkeypatch, name):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    (tmp_path / name).write_bytes(b"existing")

    with pytest.raises(JobError) as refused:
        enqueue(_request(tmp_path))
    assert refused.value.code == "OUTPUT_EXISTS"


def test_two_jobs_cannot_reserve_the_same_output(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    accepted = enqueue(_request(tmp_path, key="first"))

    with pytest.raises(JobError) as refused:
        enqueue(_request(tmp_path, key="second"))
    assert refused.value.code == "OUTPUT_RESERVED"
    import psycopg

    with psycopg.connect(postgres_url) as conn:
        count = conn.execute("SELECT count(*) FROM mapsmith_job_outputs").fetchone()[0]
        assert count == 4
        states = {row[0] for row in conn.execute("SELECT status FROM mapsmith_jobs")}
    assert states == {"queued"}
    assert accepted.status.value == "queued"


def test_windows_path_identity_is_case_insensitive(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows path semantics")
    left = canonical_dataset_path("C:\\Data\\Out.parquet", "C:\\Data")
    right = canonical_dataset_path("c:\\data\\out.parquet", "c:\\DATA")
    assert left == right


def test_path_outside_the_workspace_is_refused(tmp_path):
    with pytest.raises(JobError) as refused:
        canonical_dataset_path(str(tmp_path / ".." / "outside.parquet"), str(tmp_path))
    assert refused.value.code == "PATH_OUTSIDE_WORKSPACE"


def test_duplicate_outputs_in_one_request_are_refused(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    request = _request(tmp_path)
    request.output_paths = [request.output_paths[0], request.output_paths[0]]
    with pytest.raises(JobError) as refused:
        enqueue(request)
    assert refused.value.code == "DUPLICATE_OUTPUT"


def test_unknown_output_reservation_cannot_be_reused_across_namespaces(postgres_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    first = enqueue(_request(tmp_path, key="first"))
    second = _request(tmp_path, key="second")
    second.namespace = "other-workspace"
    other = enqueue(second)
    assert other.job_id != first.job_id
