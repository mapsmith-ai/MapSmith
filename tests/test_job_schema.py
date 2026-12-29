"""Versioned durable-job schema and real migration from the 0.16 ledger."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mapsmith.jobs.models import JobState, SchemaVersion


def test_job_states_and_schema_version_are_explicit():
    assert JobState.QUEUED.value == "queued"
    assert JobState.CANCEL_REQUESTED.value == "cancel_requested"
    version = SchemaVersion(1, "abc")
    assert version.version == 1
    assert version.checksum == "abc"


def test_legacy_job_context_remains_available_without_a_database(monkeypatch):
    from mapsmith.jobs import job

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with job("buffer_layer", {}) as (job_id, result):
        assert uuid.UUID(job_id)
        result["output"] = "unchanged.parquet"


def test_migration_creates_schema_and_is_idempotent(postgres_url):
    import psycopg

    from mapsmith.jobs.schema import current_version, migrate

    version = migrate(postgres_url)
    assert isinstance(version, SchemaVersion)
    assert version.version == 3
    assert migrate(postgres_url) == version

    with psycopg.connect(postgres_url) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
            )
        }
        assert {"mapsmith_jobs", "mapsmith_job_attempts", "mapsmith_job_outputs"} <= tables
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
            )
        }
        assert "mapsmith_jobs_idempotency_unique" in indexes
        assert "mapsmith_jobs_claimable" in indexes
        assert current_version(conn) == version


def test_original_v1_migration_is_upgraded_without_checksum_rewriting(postgres_url):
    import psycopg

    from mapsmith.jobs.schema import current_version, migrate

    with psycopg.connect(postgres_url) as conn:
        conn.execute("CREATE TABLE mapsmith_jobs (id UUID PRIMARY KEY, status TEXT NOT NULL DEFAULT 'queued')")
        conn.execute(
            "CREATE TABLE mapsmith_schema_migrations (version INTEGER PRIMARY KEY, checksum TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO mapsmith_schema_migrations VALUES (1, %s)",
            ("8fa7f78f71ebc8256d804fff6d4a48f506d26471af3725686e59a82abbe2e429",),
        )

    migrated = migrate(postgres_url)
    assert migrated.version == 3
    with psycopg.connect(postgres_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='mapsmith_jobs' AND column_name='workspace'"
        ).fetchone()[0] == 1
        assert current_version(conn) == migrated


def test_concurrent_migrations_share_one_lock(postgres_url):
    from mapsmith.jobs.schema import migrate

    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = list(pool.map(migrate, [postgres_url, postgres_url]))
    assert versions[0] == versions[1]


def test_checksum_mismatch_is_rejected(postgres_url):
    import psycopg

    from mapsmith.jobs.schema import current_version, migrate

    migrate(postgres_url)
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("UPDATE mapsmith_schema_migrations SET checksum='tampered' WHERE version=1")
        with pytest.raises(RuntimeError, match="checksum"):
            current_version(conn)


def test_newer_unknown_schema_is_rejected(postgres_url):
    import psycopg

    from mapsmith.jobs.schema import current_version, migrate

    migrate(postgres_url)
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO mapsmith_schema_migrations(version, checksum) VALUES (999, 'future')"
        )
        with pytest.raises(RuntimeError, match="newer|unsupported"):
            current_version(conn)


def test_real_0_16_ledger_is_migrated_without_inventing_recovery(postgres_url):
    import psycopg

    from mapsmith.jobs.schema import migrate

    fixture = Path(__file__).parent / "fixtures" / "mapsmith_jobs_0_16.sql"
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute(fixture.read_text(encoding="utf-8"))
    migrate(postgres_url)

    with psycopg.connect(postgres_url) as conn:
        rows = {
            str(row[0]): row
            for row in conn.execute(
                "SELECT id, status, error, namespace, idempotency_key, request_version, "
                "created_at, started_at FROM mapsmith_jobs"
            )
        }
    assert rows["00000000-0000-0000-0000-000000000001"][1] == "succeeded"
    assert rows["00000000-0000-0000-0000-000000000002"][1] == "failed"
    assert rows["00000000-0000-0000-0000-000000000002"][2] == "expected old failure"
    interrupted = rows["00000000-0000-0000-0000-000000000003"]
    assert interrupted[1] == "failed"
    assert "LEGACY_INTERRUPTED" in interrupted[2]
    for row in rows.values():
        assert row[3] == "legacy"
        assert row[4] is None
        assert row[5] == "0.16.0"
        assert row[6] == row[7]
