"""Canonical paths and create-only reservations for durable job outputs."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .models import EnqueueRequest, JobError


def canonical_dataset_path(path: str, workspace: str) -> str:
    root = Path(workspace).resolve()
    candidate = Path(path)
    resolved = (root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    normalized_root = os.path.normcase(os.path.normpath(str(root)))
    normalized = os.path.normcase(os.path.normpath(str(resolved)))
    try:
        Path(normalized).relative_to(normalized_root)
    except ValueError:
        raise JobError("PATH_OUTSIDE_WORKSPACE", "the output path is outside the job workspace") from None
    return normalized


def reserve_outputs(conn, request: EnqueueRequest, job_id) -> None:
    """Insert output and known sidecar reservations in the caller's transaction."""
    seen = set()
    for output in request.output_paths:
        final = canonical_dataset_path(output, request.workspace)
        if final in seen:
            raise JobError("DUPLICATE_OUTPUT", f"output {output!r} is declared more than once")
        seen.add(final)
        sidecars = [
            final,
            final + ".provenance.json",
            final + ".failed.provenance.json",
            final + ".plan.json",
        ]
        for position, final_path in enumerate(sidecars):
            if Path(final_path).exists():
                raise JobError("OUTPUT_EXISTS", f"output or sidecar already exists: {final_path}")
            staged = (
                Path(request.workspace)
                / ".mapsmith"
                / "jobs"
                / str(job_id)
                / "attempts"
                / "{attempt}"
                / Path(final_path).name
            )
            conn.execute(
                """
                INSERT INTO mapsmith_job_outputs (
                    namespace, job_id, logical_path, final_path, staged_path, kind, state, manifest_paths
                ) VALUES (%s, %s, %s, %s, %s, %s, 'reserved', %s)
                """,
                (
                    request.namespace,
                    job_id,
                    final_path,
                    final_path,
                    str(staged),
                    "output" if position == 0 else "sidecar",
                    "[]" if position else json.dumps(sidecars[1:]),
                ),
            )
