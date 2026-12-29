"""Sealing and create-only publication against real files and Postgres."""

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from pyproj import CRS

from conftest import _spec_problems
from mapsmith.jobs.artifacts import AttemptSeal, _reservations, publish, seal_attempt
from mapsmith.jobs.context import JobCancelled, JobContext
from mapsmith.jobs.models import EnqueueRequest
from mapsmith.jobs.schema import migrate
from mapsmith.jobs.service import JobError, enqueue, request_cancel
from mapsmith.jobs.store import claim, recover_expired
from mapsmith.provenance import ProvenanceRecord, dataset_sha256
from mapsmith.verify import Check


def _accepted(postgres_url, tmp_path, monkeypatch, name="out.parquet"):
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    migrate(postgres_url)
    output = tmp_path / name
    accepted = enqueue(
        EnqueueRequest(
            namespace="test",
            operation="buffer_layer",
            request={"input_path": str(tmp_path / "input.parquet"), "output_path": str(output)},
            idempotency_key="client-1",
            workspace=str(tmp_path),
            output_paths=[str(output)],
            created_with_version="0.16.0",
        )
    )
    claimed = claim(uuid.uuid4(), 60, namespace="test")
    assert claimed is not None and claimed.job_id == accepted.job_id
    return claimed


def _attempt_root(claimed):
    return (
        Path(claimed.workspace)
        / ".mapsmith"
        / "jobs"
        / str(claimed.job_id)
        / "attempts"
        / str(claimed.attempt)
    )


def _write_attempt(claimed):
    final = Path(claimed.request["output_path"])
    output_row = next(row for row in _reservations(claimed) if row[3] == "output")
    staged = Path(output_row[2].replace("{attempt}", str(claimed.attempt)))
    staged.parent.mkdir(parents=True)
    if final.suffix == ".shp":
        for extension, body in (
            (".shp", b"geometry"),
            (".shx", b"index"),
            (".dbf", b"attributes"),
            (".prj", CRS.from_epsg(4326).to_wkt().encode()),
            (".cpg", b"UTF-8"),
        ):
            staged.with_suffix(extension).write_bytes(body)
    elif final.suffix == ".gdb":
        (staged / "nested").mkdir(parents=True)
        (staged / "nested" / "table.bin").write_bytes(b"geodatabase")
    else:
        staged.write_bytes(b"dataset")
    manifest = Path(
        ProvenanceRecord(
            operation="buffer_layer",
            parameters={"output_path": str(staged)},
            inputs=[],
            engine={"name": "fixture", "version": "1"},
            verification=[Check("x-mapsmith:fixture", True, "fixture output").as_dict()],
        )
        .finish()
        .write_for(staged)
    )
    return final, staged, manifest


def _result(staged, manifest):
    return {
        "ran": True,
        "output": str(staged),
        "provenance": str(manifest),
        "steps": [{"output": str(staged), "provenance": str(manifest)}],
        "repair": {"manifest_path": str(manifest)},
    }


def _seal(claimed):
    final, staged, manifest = _write_attempt(claimed)
    seal = seal_attempt(
        claimed,
        _result(staged, manifest),
        required_paths=[str(final), str(final) + ".provenance.json"],
    )
    return seal, final, staged, manifest


def test_seal_has_complete_digests_and_only_logical_public_paths(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, staged, manifest = _seal(claimed)

    assert isinstance(seal, AttemptSeal)
    assert seal.result == _result(final, Path(str(final) + ".provenance.json"))
    assert seal.artifacts[0].digest == dataset_sha256(staged)
    assert (_attempt_root(claimed) / "seal.json").is_file()
    assert ".mapsmith" not in json.dumps(seal.result)
    public_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    assert public_manifest["output"]["path"] == final.as_posix()
    assert public_manifest["parameters"]["output_path"] == final.as_posix()
    assert ".mapsmith" not in json.dumps(public_manifest)
    assert _spec_problems(public_manifest) == []


def test_seal_refuses_a_missing_required_artifact(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    final = Path(claimed.request["output_path"])

    with pytest.raises(JobError) as refused:
        seal_attempt(claimed, {"ran": True}, required_paths=[str(final)])
    assert refused.value.code == "ATTEMPT_INCOMPLETE"
    assert not (_attempt_root(claimed) / "seal.json").exists()


@pytest.mark.parametrize("contents", [None, "{not json"])
def test_publish_requires_a_valid_seal(postgres_url, tmp_path, monkeypatch, contents):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    seal_path = _attempt_root(claimed) / "seal.json"
    if contents is None:
        seal_path.unlink()
    else:
        seal_path.write_text(contents, encoding="utf-8")

    with pytest.raises(JobError) as refused:
        publish(claimed, seal)
    assert refused.value.code == "INVALID_ATTEMPT_SEAL"
    assert not final.exists()


def test_publish_revalidates_the_sealed_digest(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, staged, _ = _seal(claimed)
    staged.write_bytes(b"changed after seal")

    with pytest.raises(JobError) as refused:
        publish(claimed, seal)
    assert refused.value.code == "SEAL_DIGEST_MISMATCH"
    assert not final.exists()


def test_publish_adopts_identical_existing_bytes(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    final.write_bytes(b"dataset")

    report = publish(claimed, seal)
    assert str(final) in report.adopted
    assert final.read_bytes() == b"dataset"
    assert Path(str(final) + ".provenance.json").is_file()
    assert report.result["output"] == str(final)


def test_publish_never_replaces_different_existing_bytes(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    final.write_bytes(b"somebody else")

    with pytest.raises(JobError) as refused:
        publish(claimed, seal)
    assert refused.value.code == "OUTPUT_EXISTS"
    assert final.read_bytes() == b"somebody else"
    assert not Path(str(final) + ".provenance.json").exists()


def test_seal_cannot_publish_to_an_unreserved_path(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    unreserved = tmp_path / "unreserved.parquet"
    forged_artifact = replace(
        seal.artifacts[0],
        final_path=str(unreserved),
        members=(replace(seal.artifacts[0].members[0], final_path=str(unreserved)),),
    )
    forged = replace(seal, artifacts=(forged_artifact, *seal.artifacts[1:]))
    seal_path = _attempt_root(claimed) / "seal.json"
    document = json.loads(seal_path.read_text(encoding="utf-8"))
    document["artifacts"][0]["final_path"] = str(unreserved)
    document["artifacts"][0]["members"][0]["final_path"] = str(unreserved)
    seal_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(JobError) as refused:
        publish(claimed, forged)
    assert refused.value.code == "INVALID_ATTEMPT_SEAL"
    assert not unreserved.exists()
    assert not final.exists()


def test_forged_member_destination_is_rejected(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    outside = tmp_path / "member-outside.bin"
    forged_artifact = replace(
        seal.artifacts[0],
        members=(replace(seal.artifacts[0].members[0], final_path=str(outside)),),
    )
    forged = replace(seal, artifacts=(forged_artifact, *seal.artifacts[1:]))
    seal_path = _attempt_root(claimed) / "seal.json"
    document = json.loads(seal_path.read_text(encoding="utf-8"))
    document["artifacts"][0]["members"][0]["final_path"] = str(outside)
    seal_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(JobError) as refused:
        publish(claimed, forged)
    assert refused.value.code == "INVALID_ATTEMPT_SEAL"
    assert not outside.exists()
    assert not final.exists()


def test_success_cannot_drop_a_required_manifest_from_the_seal(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    forged = replace(seal, artifacts=(seal.artifacts[0],))
    seal_path = _attempt_root(claimed) / "seal.json"
    document = json.loads(seal_path.read_text(encoding="utf-8"))
    document["artifacts"] = [document["artifacts"][0]]
    seal_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(JobError) as refused:
        publish(claimed, forged)
    assert refused.value.code == "INVALID_ATTEMPT_SEAL"
    assert not final.exists()


def test_stale_worker_cannot_publish(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("UPDATE mapsmith_jobs SET lease_token=lease_token+1 WHERE id=%s", (claimed.job_id,))

    with pytest.raises(JobError) as refused:
        publish(claimed, seal)
    assert refused.value.code == "JOB_LEASE_LOST"
    assert not final.exists()


def test_shapefile_members_publish_before_the_manifest(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch, "out.shp")
    seal, final, _, _ = _seal(claimed)
    final_members = [final.with_suffix(ext) for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg")]
    final_manifest = Path(str(final) + ".provenance.json")
    real_link = os.link

    def crash_before_manifest(source, destination):
        if Path(destination) == final_manifest:
            assert all(member.is_file() for member in final_members)
            raise RuntimeError("simulated publisher crash")
        real_link(source, destination)

    monkeypatch.setattr(os, "link", crash_before_manifest)
    with pytest.raises(RuntimeError, match="simulated publisher crash"):
        publish(claimed, seal)
    assert not final_manifest.exists()

    monkeypatch.setattr(os, "link", real_link)
    report = publish(claimed, seal)
    assert dataset_sha256(final) == seal.artifacts[0].digest
    assert final_manifest.is_file()
    assert report.result["output"] == str(final)


def test_directory_container_publishes_every_member(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch, "out.gdb")
    seal, final, staged, _ = _seal(claimed)

    report = publish(claimed, seal)
    assert (final / "nested" / "table.bin").read_bytes() == b"geodatabase"
    assert dataset_sha256(final) == dataset_sha256(staged)
    assert report.result["output"] == str(final)
    assert not (final / "seal.json").exists()


@pytest.mark.parametrize("crash_at", [1, 2])
def test_crash_during_any_artifact_recovers_without_new_attempt(
    postgres_url, tmp_path, monkeypatch, crash_at
):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    real_link = os.link
    calls = 0

    def crash_once(source, destination):
        nonlocal calls
        calls += 1
        if calls == crash_at:
            raise RuntimeError("simulated publisher crash")
        real_link(source, destination)

    monkeypatch.setattr(os, "link", crash_once)
    with pytest.raises(RuntimeError, match="simulated publisher crash"):
        publish(claimed, seal)
    monkeypatch.setattr(os, "link", real_link)

    report = publish(claimed, seal)
    assert final.read_bytes() == b"dataset"
    assert Path(str(final) + ".provenance.json").is_file()
    assert report.result["output"] == str(final)
    with psycopg.connect(postgres_url) as conn:
        assert conn.execute(
            "SELECT attempt FROM mapsmith_jobs WHERE id=%s", (claimed.job_id,)
        ).fetchone()[0] == claimed.attempt


def test_seal_on_disk_recovers_before_the_db_publishing_transition(
    postgres_url, tmp_path, monkeypatch
):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    _seal(claimed)
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE mapsmith_jobs SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
            (claimed.job_id,),
        )

    assert recover_expired() == 1
    recovered = claim(uuid.uuid4(), 60, namespace="test")
    assert recovered is not None
    assert recovered.attempt == claimed.attempt
    assert recovered.phase == "publishing"


def test_link_failure_has_no_copy_fallback(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)

    def unsupported(source, destination):
        raise OSError("hard links are unsupported")

    monkeypatch.setattr(os, "link", unsupported)
    with pytest.raises(OSError, match="hard links are unsupported"):
        publish(claimed, seal)
    assert not final.exists()


def test_concurrent_publishers_preserve_the_same_sealed_bytes(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda _: publish(claimed, seal), range(2)))

    assert final.read_bytes() == b"dataset"
    assert Path(str(final) + ".provenance.json").is_file()
    assert all(report.result["output"] == str(final) for report in reports)


def test_losing_the_lease_mid_publication_prevents_manifest_and_commit(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    seal, final, _, _ = _seal(claimed)
    real_link = os.link

    def lose_after_first(source, destination):
        real_link(source, destination)
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
            conn.execute("UPDATE mapsmith_jobs SET lease_token=lease_token+1 WHERE id=%s", (claimed.job_id,))

    monkeypatch.setattr(os, "link", lose_after_first)
    with pytest.raises(JobError) as refused:
        publish(claimed, seal)
    assert refused.value.code == "JOB_LEASE_LOST"
    assert final.is_file()
    assert not Path(str(final) + ".provenance.json").exists()
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        assert conn.execute(
            "SELECT status FROM mapsmith_jobs WHERE id=%s", (claimed.job_id,)
        ).fetchone()[0] == "running"


def test_job_context_checkpoint_honours_cancellation(postgres_url, tmp_path, monkeypatch):
    claimed = _accepted(postgres_url, tmp_path, monkeypatch)
    context = JobContext(claimed)
    context.checkpoint()
    request_cancel("test", claimed.job_id)

    with pytest.raises(JobCancelled):
        context.checkpoint()
