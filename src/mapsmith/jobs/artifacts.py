"""Canonical paths, reservations and create-only durable artifact publication."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..provenance import (
    _container_member_paths,
    _shapefile_member_paths,
    dataset_sha256,
    posix_path,
    redact_secrets,
    sha256_of,
)
from .models import Claim, EnqueueRequest, JobError


@dataclass(frozen=True)
class SealedMember:
    logical_path: str
    staged_path: str
    final_path: str
    digest: str


@dataclass(frozen=True)
class SealedArtifact:
    logical_path: str
    staged_path: str
    final_path: str
    kind: str
    digest: str
    members: tuple[SealedMember, ...]


@dataclass(frozen=True)
class AttemptSeal:
    job_id: str
    attempt: int
    artifacts: tuple[SealedArtifact, ...]
    result: dict[str, Any]


@dataclass(frozen=True)
class PublishReport:
    published: list[str]
    adopted: list[str]
    result: dict[str, Any]


_PATH_KEYS = {
    "attempted_output",
    "input",
    "input_path",
    "input_paths",
    "manifest",
    "manifest_path",
    "output",
    "output_path",
    "path",
    "plan_manifest",
    "provenance",
    "provenance_path",
}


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
        candidate = Path(output)
        logical = str((Path(request.workspace) / candidate).resolve()) if not candidate.is_absolute() else str(candidate.resolve())
        final = canonical_dataset_path(output, request.workspace)
        if final in seen:
            raise JobError("DUPLICATE_OUTPUT", f"output {output!r} is declared more than once")
        seen.add(final)
        sidecars = [
            (logical, final),
            (logical + ".provenance.json", final + ".provenance.json"),
            (logical + ".failed.provenance.json", final + ".failed.provenance.json"),
            (logical + ".plan.json", final + ".plan.json"),
        ]
        for position, (logical_path, final_path) in enumerate(sidecars):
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
                    logical_path,
                    final_path,
                    str(staged),
                    "output" if position == 0 else "sidecar",
                    "[]" if position else json.dumps([item[0] for item in sidecars[1:]]),
                ),
            )


def _attempt_root(claim: Claim) -> Path:
    return (
        Path(claim.workspace)
        / ".mapsmith"
        / "jobs"
        / str(claim.job_id)
        / "attempts"
        / str(claim.attempt)
    )


def _seal_path(workspace: str, job_id, attempt: int) -> Path:
    return Path(workspace) / ".mapsmith" / "jobs" / str(job_id) / "attempts" / str(attempt) / "seal.json"


def seal_is_valid(workspace: str, job_id, attempt: int) -> bool:
    try:
        document = json.loads(_seal_path(workspace, job_id, attempt).read_text(encoding="utf-8"))
        return (
            document.get("seal_version") == 1
            and document.get("job_id") == str(job_id)
            and document.get("attempt") == attempt
            and isinstance(document.get("result"), dict)
            and isinstance(document.get("artifacts"), list)
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _reservations(claim: Claim):
    from .store import _connect, _verify

    with _connect() as conn:
        _verify(conn)
        return list(
            conn.execute(
                """
                SELECT logical_path, final_path, staged_path, kind
                FROM mapsmith_job_outputs
                WHERE job_id=%s
                ORDER BY CASE kind WHEN 'output' THEN 0 ELSE 1 END, logical_path
                """,
                (claim.job_id,),
            )
        )


def _contained_staging(root: Path, template: str, attempt: int) -> Path:
    staged = Path(template.replace("{attempt}", str(attempt))).resolve()
    try:
        staged.relative_to(root.resolve())
    except ValueError:
        raise JobError("INVALID_ATTEMPT_SEAL", "an artifact escapes the attempt directory") from None
    return staged


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _artifact_from_reservation(claim: Claim, row) -> SealedArtifact | None:
    logical, final, template, kind = row
    staged = _contained_staging(_attempt_root(claim), template, claim.attempt)
    if not staged.exists():
        return None
    if _is_link(staged):
        raise JobError("ATTEMPT_INCOMPLETE", "linked staging artifacts are not accepted")

    members: list[SealedMember] = []
    if kind == "output" and staged.suffix.lower() == ".shp":
        for suffix, member in _shapefile_member_paths(staged).items():
            if _is_link(member):
                raise JobError("ATTEMPT_INCOMPLETE", "linked shapefile members are not accepted")
            members.append(
                SealedMember(
                    logical_path=str(Path(logical).with_suffix(suffix)),
                    staged_path=str(member),
                    final_path=str(Path(final).with_suffix(suffix)),
                    digest=sha256_of(member),
                )
            )
    elif kind == "output" and staged.suffix.lower() == ".gdb" and staged.is_dir():
        for relative, member in _container_member_paths(staged).items():
            members.append(
                SealedMember(
                    logical_path=str(Path(logical) / relative),
                    staged_path=str(member),
                    final_path=str(Path(final) / relative),
                    digest=sha256_of(member),
                )
            )
    elif staged.is_file():
        members.append(
            SealedMember(
                logical_path=logical,
                staged_path=str(staged),
                final_path=final,
                digest=sha256_of(staged),
            )
        )
    else:
        raise JobError("ATTEMPT_INCOMPLETE", f"unsupported or empty artifact: {logical}")
    return SealedArtifact(logical, str(staged), final, kind, dataset_sha256(staged), tuple(members))


def _publicize(value: Any, mapping: dict[str, str], key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {name: _publicize(item, mapping, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_publicize(item, mapping, key) for item in value]
    if isinstance(value, str) and key in _PATH_KEYS:
        normalized = os.path.normcase(os.path.normpath(value))
        if normalized in mapping:
            return mapping[normalized]
    return value


def _contains_private_path(value: Any, root: Path) -> bool:
    if isinstance(value, dict):
        return any(_contains_private_path(item, root) for item in value.values())
    if isinstance(value, list):
        return any(_contains_private_path(item, root) for item in value)
    if isinstance(value, str):
        return str(root) in value or root.as_posix() in value
    return False


def _normalize_manifest(artifact: SealedArtifact, mapping: dict[str, str], root: Path) -> SealedArtifact:
    if artifact.kind != "sidecar" or not artifact.logical_path.endswith(".json"):
        return artifact
    try:
        document = json.loads(Path(artifact.staged_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobError("INVALID_ATTEMPT_SEAL", "a public manifest is not valid JSON") from exc
    manifest_mapping = {staged: posix_path(logical) for staged, logical in mapping.items()}
    public = redact_secrets(_publicize(document, manifest_mapping))
    if _contains_private_path(public, root):
        raise JobError("PRIVATE_PATH_IN_RESULT", "a public manifest still contains a staging path")
    Path(artifact.staged_path).write_text(
        json.dumps(public, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    member = artifact.members[0]
    normalized = SealedMember(
        member.logical_path, member.staged_path, member.final_path, sha256_of(member.staged_path)
    )
    return SealedArtifact(
        artifact.logical_path,
        artifact.staged_path,
        artifact.final_path,
        artifact.kind,
        normalized.digest,
        (normalized,),
    )


def _document(seal: AttemptSeal) -> dict[str, Any]:
    return {
        "seal_version": 1,
        "job_id": seal.job_id,
        "attempt": seal.attempt,
        "result": seal.result,
        "artifacts": [
            {
                "logical_path": artifact.logical_path,
                "staged_path": artifact.staged_path,
                "final_path": artifact.final_path,
                "kind": artifact.kind,
                "digest": artifact.digest,
                "members": [member.__dict__ for member in artifact.members],
            }
            for artifact in seal.artifacts
        ],
    }


def seal_attempt(
    claim: Claim, result: dict[str, Any], *, required_paths: list[str]
) -> AttemptSeal:
    root = _attempt_root(claim)
    required = {canonical_dataset_path(path, claim.workspace) for path in required_paths}
    artifacts = [
        artifact
        for row in _reservations(claim)
        if (artifact := _artifact_from_reservation(claim, row)) is not None
    ]
    present = {artifact.final_path for artifact in artifacts}
    if not required <= present:
        raise JobError("ATTEMPT_INCOMPLETE", "one or more required artifacts were not sealed")

    mapping: dict[str, str] = {}
    for artifact in artifacts:
        mapping[os.path.normcase(os.path.normpath(artifact.staged_path))] = artifact.logical_path
        for member in artifact.members:
            mapping[os.path.normcase(os.path.normpath(member.staged_path))] = member.logical_path
    artifacts = [_normalize_manifest(artifact, mapping, root) for artifact in artifacts]
    public_result = redact_secrets(_publicize(result, mapping))
    if _contains_private_path(public_result, root):
        raise JobError("PRIVATE_PATH_IN_RESULT", "the public result still contains a staging path")
    seal = AttemptSeal(str(claim.job_id), claim.attempt, tuple(artifacts), public_result)

    root.mkdir(parents=True, exist_ok=True)
    temporary = root / ".seal.json.tmp"
    temporary.write_text(json.dumps(_document(seal), sort_keys=True), encoding="utf-8")
    os.replace(temporary, root / "seal.json")
    return seal


def _load_seal(claim: Claim) -> AttemptSeal:
    try:
        raw = json.loads((_attempt_root(claim) / "seal.json").read_text(encoding="utf-8"))
        if raw.get("seal_version") != 1 or raw.get("job_id") != str(claim.job_id):
            raise JobError("INVALID_ATTEMPT_SEAL", "wrong seal identity")
        if raw.get("attempt") != claim.attempt or not isinstance(raw.get("result"), dict):
            raise JobError("INVALID_ATTEMPT_SEAL", "wrong seal attempt or result")
        artifacts = tuple(
            SealedArtifact(
                artifact["logical_path"],
                artifact["staged_path"],
                artifact["final_path"],
                artifact["kind"],
                artifact["digest"],
                tuple(SealedMember(**member) for member in artifact["members"]),
            )
            for artifact in raw["artifacts"]
        )
        seal = AttemptSeal(str(claim.job_id), claim.attempt, artifacts, raw["result"])
        reserved = {row[1]: row for row in _reservations(claim)}
        for artifact in seal.artifacts:
            staged = Path(artifact.staged_path).resolve()
            staged.relative_to(_attempt_root(claim).resolve())
            canonical_dataset_path(artifact.final_path, claim.workspace)
            reservation = reserved.get(artifact.final_path)
            if reservation is None or artifact.logical_path != reservation[0]:
                raise JobError("INVALID_ATTEMPT_SEAL", "artifact is not reserved")
            expected_staged = _contained_staging(_attempt_root(claim), reservation[2], claim.attempt)
            if staged != expected_staged:
                raise JobError("INVALID_ATTEMPT_SEAL", "artifact staging path differs from its reservation")
            if not artifact.members or not artifact.digest:
                raise JobError("INVALID_ATTEMPT_SEAL", "empty artifact")
        return seal
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise JobError("INVALID_ATTEMPT_SEAL", "the attempt has no valid seal") from exc


def load_seal(claim: Claim) -> AttemptSeal:
    return _load_seal(claim)


def _begin_publication(claim: Claim, seal: AttemptSeal) -> None:
    from psycopg.types.json import Jsonb

    from .store import _connect, _verify

    with _connect() as conn:
        _verify(conn)
        with conn.transaction():
            owned = conn.execute(
                """
                UPDATE mapsmith_jobs SET heartbeat_at=now(), updated_at=now()
                WHERE id=%s AND lease_owner=%s AND lease_token=%s
                  AND status IN ('running', 'cancel_requested')
                RETURNING id
                """,
                (claim.job_id, claim.worker_id, claim.lease_token),
            ).fetchone()
            if owned is None:
                raise JobError("JOB_LEASE_LOST", "the worker no longer owns this job")
            conn.execute(
                """
                INSERT INTO mapsmith_job_attempts (
                    job_id, attempt, worker_id, lease_token, phase, sealed_at, result
                ) VALUES (%s, %s, %s, %s, 'publishing', now(), %s)
                ON CONFLICT (job_id, attempt) DO UPDATE SET
                    worker_id=EXCLUDED.worker_id, lease_token=EXCLUDED.lease_token,
                    phase='publishing', sealed_at=COALESCE(mapsmith_job_attempts.sealed_at, now()),
                    result=EXCLUDED.result
                """,
                (claim.job_id, claim.attempt, claim.worker_id, claim.lease_token, Jsonb(seal.result)),
            )
            for artifact in seal.artifacts:
                conn.execute(
                    """
                    UPDATE mapsmith_job_outputs
                    SET state=CASE WHEN state='published' THEN 'published' ELSE 'staged' END,
                        digest=%s, staged_path=%s, updated_at=now()
                    WHERE job_id=%s AND final_path=%s
                    """,
                    (artifact.digest, artifact.staged_path, claim.job_id, artifact.final_path),
                )


def _complete_publication(claim: Claim, seal: AttemptSeal) -> None:
    from .store import _connect, _verify

    with _connect() as conn:
        _verify(conn)
        with conn.transaction():
            owned = conn.execute(
                """
                UPDATE mapsmith_jobs SET heartbeat_at=now(), updated_at=now()
                WHERE id=%s AND lease_owner=%s AND lease_token=%s
                  AND status IN ('running', 'cancel_requested')
                RETURNING id
                """,
                (claim.job_id, claim.worker_id, claim.lease_token),
            ).fetchone()
            if owned is None:
                raise JobError("JOB_LEASE_LOST", "the worker no longer owns this job")
            conn.execute(
                """
                UPDATE mapsmith_job_outputs
                SET state='published', published_at=COALESCE(published_at, now()), updated_at=now()
                WHERE job_id=%s AND final_path=ANY(%s)
                """,
                (claim.job_id, [artifact.final_path for artifact in seal.artifacts]),
            )


def _verify_sealed_bytes(seal: AttemptSeal) -> None:
    for artifact in seal.artifacts:
        try:
            if dataset_sha256(artifact.staged_path) != artifact.digest:
                raise JobError("SEAL_DIGEST_MISMATCH", "staged bytes changed after sealing")
            for member in artifact.members:
                if _is_link(Path(member.staged_path)) or sha256_of(member.staged_path) != member.digest:
                    raise JobError("SEAL_DIGEST_MISMATCH", "staged bytes changed after sealing")
        except OSError as exc:
            raise JobError("SEAL_DIGEST_MISMATCH", "sealed bytes are no longer readable") from exc


def _link_create_only(member: SealedMember) -> str:
    source = Path(member.staged_path)
    destination = Path(member.final_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or _is_link(destination):
        if destination.is_file() and not _is_link(destination) and sha256_of(destination) == member.digest:
            return "adopted"
        raise JobError("OUTPUT_EXISTS", f"refusing to replace an existing artifact: {member.final_path}")
    try:
        os.link(source, destination)
    except FileExistsError:
        if destination.is_file() and not _is_link(destination) and sha256_of(destination) == member.digest:
            return "adopted"
        raise JobError("OUTPUT_EXISTS", f"refusing to replace an existing artifact: {member.final_path}") from None
    if sha256_of(destination) != member.digest:
        raise JobError("SEAL_DIGEST_MISMATCH", "the published bytes differ from the seal")
    return "published"


def publish(claim: Claim, seal: AttemptSeal) -> PublishReport:
    authoritative = _load_seal(claim)
    if authoritative != seal:
        raise JobError("INVALID_ATTEMPT_SEAL", "the supplied seal differs from the sealed attempt")
    _verify_sealed_bytes(authoritative)
    _begin_publication(claim, authoritative)

    published: list[str] = []
    adopted: list[str] = []
    members = [
        member
        for artifact in authoritative.artifacts
        for member in artifact.members
    ]
    members.sort(key=lambda member: str(member.final_path).endswith(".json"))
    for member in members:
        from .store import heartbeat

        if heartbeat(claim) == "lost":
            raise JobError("JOB_LEASE_LOST", "the worker no longer owns this job")
        outcome = _link_create_only(member)
        (published if outcome == "published" else adopted).append(member.logical_path)
    _complete_publication(claim, authoritative)
    return PublishReport(published, adopted, authoritative.result)
