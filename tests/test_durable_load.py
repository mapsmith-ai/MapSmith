"""Bounded concurrent load through real MCP clients and durable workers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "benchmarks"))

import durable_load


@pytest.mark.slow
@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_concurrent_mcp_load_preserves_durable_invariants(
    postgres_url, tmp_path, transport
):
    """A lost job, late cancel success, replay mismatch or broken artifact fails."""
    report = durable_load.run_load(
        database_url=postgres_url,
        workspace=tmp_path / "workspace",
        config=durable_load.LoadConfig(
            jobs=5,
            clients=3,
            workers=2,
            transport=transport,
            timeout_seconds=120,
            restart_worker=True,
        ),
    )
    (tmp_path / "durable-load-report.json").write_text(
        durable_load.serialize_report(report), encoding="utf-8"
    )

    assert report["passed"], json.dumps(report, indent=2)
    assert report["jobs"]["accepted"] == 5
    assert report["jobs"]["succeeded"] == 3
    assert report["jobs"]["cancelled"] == 2
    assert report["jobs"]["failed"] == 0
    assert report["idempotency"]["replays"] == 5
    assert report["idempotency"]["conflicts_rejected"] == 1
    assert report["idempotency"]["collisions_preserved"] == 1
    assert report["workers"]["restarts"] == 1
    assert report["workers"]["recovered_jobs"] == 1
    assert report["workers"]["unexpected_exits"] == 0
    assert report["errors"] == []
    assert report["duration_seconds"] < 120
    recovered = next(
        job for job in report["job_results"] if job["scenario"] == "worker_recovery"
    )
    assert recovered["attempt"] >= 2
    running_cancel = next(
        job for job in report["job_results"] if job["scenario"] == "running_cancel"
    )
    assert running_cancel["execution_started"] is True
    assert running_cancel["status"] == "cancelled"


def test_stable_poll_rechecks_durable_state_across_a_terminal_race(monkeypatch):
    """A success between the first durable read and the task read is not a mismatch."""
    import time
    from types import SimpleNamespace

    import anyio

    views = iter(
        [
            {"status": "running"},
            {"status": "succeeded", "attempt": 1},
        ]
    )
    calls = 0

    async def ordinary_view(client, job_id):
        nonlocal calls
        calls += 1
        return next(views)

    class Client:
        async def request(self, method, params):
            return SimpleNamespace(status="completed")

    monkeypatch.setattr(durable_load, "_ordinary_view", ordinary_view)
    view = anyio.run(
        durable_load._poll, Client(), "stable", "job", time.monotonic() + 5
    )

    assert view["status"] == "succeeded"
    assert calls == 2


def test_latency_p95_uses_nearest_rank():
    """The upper-tail observation cannot be rounded down to a faster job."""
    measured = durable_load._percentiles([float(value) for value in range(1, 13)])

    assert measured == {"count": 12, "p50": 6.5, "p95": 12.0, "max": 12.0}


def test_report_errors_do_not_leak_credentials_or_local_paths(tmp_path):
    database = "postgresql://user:secret-password@db.example/jobs"
    error = RuntimeError(f"failed on {database} and {tmp_path}/private/file.parquet")

    redacted = durable_load._redact(error, database, tmp_path)

    assert redacted == "RuntimeError"
    assert "secret-password" not in redacted
    assert str(tmp_path) not in redacted


def test_artifact_validation_rejects_bytes_that_differ_from_the_seal(tmp_path):
    output = tmp_path / "result.parquet"
    output.write_bytes(b"self-consistent replacement")
    seal = tmp_path / ".mapsmith" / "jobs" / "job" / "attempts" / "1" / "seal.json"
    seal.parent.mkdir(parents=True)
    import hashlib

    sealed_digest = hashlib.sha256(b"original dataset").hexdigest()
    seal.write_text(
        json.dumps(
            {
                "attempt": 1,
                "artifacts": [
                    {
                        "final_path": str(output),
                        "digest": sealed_digest,
                        "members": [
                            {"final_path": str(output), "digest": sealed_digest}
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    records = [
        {
            "job_id": "job",
            "attempt": 1,
            "status": "succeeded",
            "specification": {"output": output, "expected": "succeeded"},
        }
    ]

    assert durable_load._artifact_errors(records, tmp_path) == ["SEAL_DIGEST_MISMATCH"]


def test_posix_terminate_kills_attempt_descendants(monkeypatch):
    """A worker in a new attempt session must not leave the attempt alive."""
    import signal

    class Process:
        pid = 100

        def poll(self):
            return None

        def wait(self, timeout):
            return 0

    process = Process()
    kills = []

    def ps(*args, **kwargs):
        return type("Result", (), {"stdout": "100 1\n200 100\n300 200\n"})()

    monkeypatch.setattr(durable_load.os, "name", "posix")
    monkeypatch.setattr(durable_load.subprocess, "run", ps)
    monkeypatch.setattr(durable_load.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    monkeypatch.setattr(durable_load.signal, "SIGKILL", 9, raising=False)

    durable_load._terminate(process)

    assert (300, signal.SIGKILL) in kills
    assert (200, signal.SIGKILL) in kills
    assert (100, signal.SIGKILL) in kills


def test_unexpected_worker_exit_invalidates_the_report(tmp_path):
    report = durable_load._make_report(
        durable_load.LoadConfig(jobs=4),
        [],
        0,
        0,
        0,
        0,
        1.0,
        "2027-01-01T00:00:00+00:00",
        {},
        {"unexpected_exits": 1},
        [],
        tmp_path,
    )

    assert report["passed"] is False
    assert report["invariants"]["no_client_or_worker_errors"] is False


def test_malformed_seal_is_a_reported_artifact_error(tmp_path):
    output = tmp_path / "result.parquet"
    output.write_bytes(b"dataset")
    records = [
        {
            "job_id": "missing-seal",
            "attempt": 1,
            "status": "succeeded",
            "specification": {"output": output, "expected": "succeeded"},
        }
    ]

    assert durable_load._artifact_errors(records, tmp_path) == ["INVALID_ATTEMPT_SEAL"]


def test_artifact_validation_requires_the_requested_output(tmp_path):
    expected = tmp_path / "expected.parquet"
    unrelated = tmp_path / "unrelated.parquet"
    unrelated.write_bytes(b"other dataset")
    manifest = Path(str(unrelated) + ".provenance.json")
    manifest.write_text('{"output": {"sha256": "wrong"}}', encoding="utf-8")
    seal = tmp_path / ".mapsmith" / "jobs" / "job" / "attempts" / "1" / "seal.json"
    seal.parent.mkdir(parents=True)
    seal.write_text(
        json.dumps(
            {
                "attempt": 1,
                "artifacts": [
                    {
                        "final_path": str(unrelated),
                        "digest": "unused",
                        "members": [{"final_path": str(unrelated), "digest": "unused"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    records = [
        {
            "job_id": "job",
            "attempt": 1,
            "status": "succeeded",
            "specification": {"output": expected, "expected": "succeeded"},
        }
    ]

    assert durable_load._artifact_errors(records, tmp_path) == ["MISSING_EXPECTED_OUTPUT"]


def test_artifact_validation_checks_the_provenance_dataset_digest(tmp_path):
    import hashlib

    output = tmp_path / "result.parquet"
    output.write_bytes(b"actual dataset")
    manifest = Path(str(output) + ".provenance.json")
    manifest.write_text('{"output": {"sha256": "wrong"}}', encoding="utf-8")
    digest = hashlib.sha256(b"actual dataset").hexdigest()
    seal = tmp_path / ".mapsmith" / "jobs" / "job" / "attempts" / "1" / "seal.json"
    seal.parent.mkdir(parents=True)
    seal.write_text(
        json.dumps(
            {
                "attempt": 1,
                "artifacts": [
                    {
                        "final_path": str(output),
                        "digest": digest,
                        "members": [{"final_path": str(output), "digest": digest}],
                    },
                    {
                        "final_path": str(manifest),
                        "digest": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                        "members": [
                            {
                                "final_path": str(manifest),
                                "digest": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    records = [
        {
            "job_id": "job",
            "attempt": 1,
            "status": "succeeded",
            "specification": {"output": output, "expected": "succeeded"},
        }
    ]

    assert durable_load._artifact_errors(records, tmp_path) == ["PROVENANCE_DIGEST_MISMATCH"]


def test_artifact_validation_requires_the_manifest_in_the_seal(tmp_path):
    import hashlib

    output = tmp_path / "result.parquet"
    output.write_bytes(b"actual dataset")
    manifest = Path(str(output) + ".provenance.json")
    manifest.write_text(
        json.dumps({"output": {"sha256": hashlib.sha256(b"actual dataset").hexdigest()}}),
        encoding="utf-8",
    )
    digest = hashlib.sha256(b"actual dataset").hexdigest()
    seal = tmp_path / ".mapsmith" / "jobs" / "job" / "attempts" / "1" / "seal.json"
    seal.parent.mkdir(parents=True)
    seal.write_text(
        json.dumps(
            {
                "attempt": 1,
                "artifacts": [
                    {
                        "final_path": str(output),
                        "digest": digest,
                        "members": [{"final_path": str(output), "digest": digest}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    records = [
        {
            "job_id": "job",
            "attempt": 1,
            "status": "succeeded",
            "specification": {"output": output, "expected": "succeeded"},
        }
    ]

    assert durable_load._artifact_errors(records, tmp_path) == ["MISSING_EXPECTED_OUTPUT"]
