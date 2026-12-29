CREATE TABLE mapsmith_jobs (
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

INSERT INTO mapsmith_jobs (id, operation, params, status, error, artifact, manifest, started_at, finished_at) VALUES
('00000000-0000-0000-0000-000000000001', 'buffer_layer', '{"input":"old.parquet"}', 'completed', NULL, 'old.parquet', '{}', '2026-12-01T10:00:00Z', '2026-12-01T10:00:01Z'),
('00000000-0000-0000-0000-000000000002', 'buffer_layer', '{"input":"failed.parquet"}', 'failed', 'expected old failure', NULL, '{}', '2026-12-01T11:00:00Z', '2026-12-01T11:00:01Z'),
('00000000-0000-0000-0000-000000000003', 'buffer_layer', '{"input":"interrupted.parquet"}', 'running', NULL, NULL, '{}', '2026-12-01T12:00:00Z', NULL);
