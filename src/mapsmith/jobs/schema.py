"""Transactional, versioned schema migrations for durable MapSmith jobs."""

from __future__ import annotations

import hashlib

from .models import SchemaVersion

_LOCK_KEY = -7176795603190411074

_V1_SQL = """
CREATE TABLE IF NOT EXISTS mapsmith_jobs (
    id UUID PRIMARY KEY,
    operation TEXT NOT NULL,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT,
    artifact TEXT,
    manifest JSONB,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

ALTER TABLE mapsmith_jobs
    ADD COLUMN IF NOT EXISTS namespace TEXT NOT NULL DEFAULT 'legacy',
    ADD COLUMN IF NOT EXISTS idempotency_key TEXT,
    ADD COLUMN IF NOT EXISTS request_sha256 TEXT,
    ADD COLUMN IF NOT EXISTS request_version TEXT NOT NULL DEFAULT '0.16.0',
    ADD COLUMN IF NOT EXISTS request JSONB,
    ADD COLUMN IF NOT EXISTS result JSONB,
    ADD COLUMN IF NOT EXISTS diagnostics TEXT,
    ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS run_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS attempt INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 3,
    ADD COLUMN IF NOT EXISTS lease_owner UUID,
    ADD COLUMN IF NOT EXISTS lease_token BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cancel_requested_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS created_with_version TEXT NOT NULL DEFAULT '0.16.0';

ALTER TABLE mapsmith_jobs ALTER COLUMN status SET DEFAULT 'queued';
UPDATE mapsmith_jobs SET created_at = started_at WHERE request_version = '0.16.0' AND request IS NULL;
UPDATE mapsmith_jobs SET status = 'succeeded' WHERE status = 'completed';
UPDATE mapsmith_jobs
    SET status = 'failed', error = COALESCE(error, 'LEGACY_INTERRUPTED'), finished_at = COALESCE(finished_at, now())
    WHERE status = 'running' AND request IS NULL;

ALTER TABLE mapsmith_jobs
    ADD CONSTRAINT mapsmith_jobs_attempt_bounds CHECK (attempt >= 0 AND max_attempts >= 1),
    ADD CONSTRAINT mapsmith_jobs_status_valid CHECK (
        status IN ('queued', 'running', 'retry_wait', 'cancel_requested', 'succeeded', 'failed', 'cancelled')
    );

CREATE UNIQUE INDEX IF NOT EXISTS mapsmith_jobs_idempotency_unique
    ON mapsmith_jobs (namespace, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS mapsmith_jobs_claimable
    ON mapsmith_jobs (status, run_at, lease_expires_at);

CREATE TABLE IF NOT EXISTS mapsmith_job_attempts (
    job_id UUID NOT NULL REFERENCES mapsmith_jobs(id),
    attempt INTEGER NOT NULL CHECK (attempt >= 1),
    worker_id UUID NOT NULL,
    lease_token BIGINT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('executing', 'publishing')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sealed_at TIMESTAMPTZ,
    result JSONB,
    error TEXT,
    diagnostics TEXT,
    PRIMARY KEY (job_id, attempt)
);

CREATE TABLE IF NOT EXISTS mapsmith_job_outputs (
    namespace TEXT NOT NULL,
    job_id UUID NOT NULL REFERENCES mapsmith_jobs(id),
    logical_path TEXT NOT NULL,
    final_path TEXT NOT NULL,
    staged_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'staged', 'publishing', 'published', 'released')),
    digest TEXT,
    manifest_paths JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ,
    PRIMARY KEY (job_id, logical_path)
);
CREATE UNIQUE INDEX IF NOT EXISTS mapsmith_job_outputs_active_unique
    ON mapsmith_job_outputs (namespace, final_path)
    WHERE state IN ('reserved', 'staged', 'publishing', 'published');
"""


_V2_SQL = """
ALTER TABLE mapsmith_jobs
    ADD COLUMN IF NOT EXISTS workspace TEXT NOT NULL DEFAULT '';
"""

_V3_SQL = """
ALTER TABLE mapsmith_jobs ALTER COLUMN status SET DEFAULT 'running';
"""


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


_VERSIONS = (
    SchemaVersion(1, _checksum(_V1_SQL)),
    SchemaVersion(2, _checksum(_V2_SQL)),
    SchemaVersion(3, _checksum(_V3_SQL)),
)
_CURRENT = _VERSIONS[-1]


def _ensure_migration_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mapsmith_schema_migrations (
            version INTEGER PRIMARY KEY,
            checksum TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def _stored_versions(conn) -> list[tuple[int, str]]:
    from .db import load_psycopg

    psycopg = load_psycopg()
    try:
        return list(conn.execute("SELECT version, checksum FROM mapsmith_schema_migrations ORDER BY version"))
    except psycopg.errors.UndefinedTable:
        return []


def _check_known(rows: list[tuple[int, str]]) -> None:
    known = {version.version: version.checksum for version in _VERSIONS}
    for version, checksum in rows:
        if version not in known:
            raise RuntimeError(f"unsupported or newer schema version {version}")
        if checksum != known[version]:
            raise RuntimeError(f"schema migration {version} checksum mismatch")


def current_version(conn) -> SchemaVersion:
    """Return and verify the current supported schema version."""
    rows = _stored_versions(conn)
    _check_known(rows)
    if not rows:
        raise RuntimeError("durable job schema is not migrated; run mapsmith-jobs migrate")
    stored = max(version for version, _ in rows)
    if stored != _CURRENT.version:
        raise RuntimeError(f"unsupported schema version {stored}; run mapsmith-jobs migrate")
    return _CURRENT


def migrate(database_url: str) -> SchemaVersion:
    """Migrate a database to the current durable-job schema, atomically per version."""
    from .db import load_psycopg

    psycopg = load_psycopg()
    with psycopg.connect(database_url) as conn:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            _ensure_migration_table(conn)
            rows = _stored_versions(conn)
            _check_known(rows)
            installed = {version for version, _ in rows}
            for migration in _VERSIONS:
                if migration.version in installed:
                    continue
                if migration.version == 1:
                    conn.execute(_V1_SQL)
                elif migration.version == 2:
                    conn.execute(_V2_SQL)
                elif migration.version == 3:
                    conn.execute(_V3_SQL)
                conn.execute(
                    "INSERT INTO mapsmith_schema_migrations(version, checksum) VALUES (%s, %s)",
                    (migration.version, migration.checksum),
                )
        return current_version(conn)
