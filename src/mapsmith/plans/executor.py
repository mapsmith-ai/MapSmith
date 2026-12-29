"""Plan execution: validated first, sequential, audit trail always on disk.

Execution never starts on an invalid plan (execute() re-validates — trusting a
stale validate_plan result would be a TOCTOU hole). Steps run in list order;
the first failure stops the run, but everything already produced — outputs and
their per-step provenance manifests — stays on disk, and the plan manifest is
written even for partial runs: the audit trail survives the error, same
invariant as every MapSmith writer.

Deterministic repair happens inside the writers (verify.repair_and_reverify),
which is the only place that knows how to fix an output mechanically; what
reaches here are the results, including non-critical warnings the plan echoes
back per step so a completed run that produced nothing cannot look like a win.
"""

from __future__ import annotations

import copy
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

from .. import verify
from ..errors import DomainImportError, DomainRuntimeError, DomainTypeError, DomainValueError
from ..jobs.context import JobCancelled
from ..provenance import redact_secrets
from .models import REFERENCE, Plan, RepairRequest
from .registry import BINDINGS
from .repair import RepairRefusal, metadata, prepare
from .validator import validate

logger = logging.getLogger(__name__)

# step-result keys worth echoing back to the agent (full details live in provenance)
_ECHO_KEYS = (
    "output", "provenance", "feature_count", "field_name", "crs", "engine_used", "verified",
    "warnings",  # non-critical verification failures (empty results, disjoint inputs)
    "repairs",  # geometry MapSmith rewrote: must not be invisible at plan level
)


def _public_error(exc: Exception) -> str:
    if isinstance(exc, (DomainValueError, DomainTypeError, DomainRuntimeError, DomainImportError)):
        return f"{type(exc).__name__}: {exc}"
    return (
        f"{type(exc).__name__}: operation failed; internal diagnostics are in the "
        "plan manifest and server log"
    )


def execute(plan: Plan, repair: RepairRequest | None = None, *, context=None) -> dict[str, Any]:
    """Validate, then run the plan. Returns per-step results and the plan manifest."""
    report = validate(plan)
    if not report.valid:
        return {
            "executed": False,
            "reason": "plan failed validation — nothing was run",
            "validation": report.model_dump(),
        }
    try:
        repair_context = prepare(repair, plan)
    except RepairRefusal as exc:
        return {
            "executed": False,
            "reason": str(exc),
            "error": {"code": exc.code, "message": str(exc)},
            "repair": exc.repair,
        }

    started = datetime.now(UTC).isoformat()
    outputs: dict[str, str] = {}
    steps: list[dict[str, Any]] = []
    failure: dict[str, Any] | None = None
    last_produced_output: str | None = None

    for step in plan.steps:
        binding = BINDINGS[step.operation]
        kwargs = _resolve_arguments(
            step.arguments, outputs, (*binding.input_args, *binding.list_input_args)
        )
        if step.operation == "run_sql":
            kwargs = _resolve_sql_literals(step.arguments, kwargs, outputs)
        record: dict[str, Any] = {"id": step.id, "operation": step.operation}
        if binding.output_arg:
            value = kwargs.get(binding.output_arg)
            if isinstance(value, str) and value:
                outputs[step.id] = value
                record["attempted_output"] = value
        clock = time.perf_counter()
        try:
            if context is not None:
                context.checkpoint()
                kwargs = context.map_arguments(kwargs)
            result = binding.loader()(**kwargs)
        except JobCancelled:
            record["status"] = "cancelled"
            record["error"] = "job cancelled"
            record["elapsed_ms"] = round((time.perf_counter() - clock) * 1000, 1)
            failure = {
                "step_id": step.id,
                "error": "job cancelled",
                "kind": "cancelled",
            }
            record["failure"] = failure
            steps.append(record)
            break
        except Exception as exc:
            if context is not None:
                context.record_exception()
            record["status"] = "failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
            record["elapsed_ms"] = round((time.perf_counter() - clock) * 1000, 1)
            failure = {
                "step_id": step.id,
                "error": _public_error(exc),
                "kind": "verification" if isinstance(exc, verify.VerificationError) else "runtime",
            }
            if not isinstance(
                exc, (DomainValueError, DomainTypeError, DomainRuntimeError, DomainImportError)
            ):
                logger.exception("plan step %s (%s) failed", step.id, step.operation)
            if isinstance(exc, verify.VerificationError):
                failure["checks"] = [
                    {
                        **check.as_dict(),
                        "observed": check.observed,
                        "expected": check.expected,
                    }
                    for check in exc.failures
                ]
                failure["manifest"] = exc.manifest
            record["failure"] = failure
            steps.append(record)
            break
        record["status"] = "ok"
        record["elapsed_ms"] = round((time.perf_counter() - clock) * 1000, 1)
        if isinstance(result, dict):
            for key in _ECHO_KEYS:
                if key in result:
                    record[key] = result[key]
        if binding.output_arg:
            value = kwargs.get(binding.output_arg)
            if isinstance(value, str) and value:
                outputs[step.id] = value
                last_produced_output = value
        steps.append(record)
        if context is not None:
            context.journal_step(record)

    manifest_path = _write_plan_manifest(
        plan, report, steps, outputs, started, repair_context, failure, last_produced_output
    )
    public_steps = copy.deepcopy(steps)
    if failure:
        for record in public_steps:
            if record["id"] == failure["step_id"]:
                record["error"] = failure["error"]
    response: dict[str, Any] = {
        "executed": failure is None,
        "plan_sha256": plan.sha256(),
        "steps": public_steps,
        "plan_manifest": manifest_path,
        "repair": metadata(
            repair_context, executed=failure is None, failure=failure,
            manifest_path=manifest_path,
        ),
    }
    if failure:
        if failure.get("kind") == "cancelled":
            response["cancelled"] = True
        response["failed_step"] = failure
        response["reason"] = (
            f"step '{failure['step_id']}' failed; earlier outputs and their "
            "provenance manifests are kept on disk"
        )
    if report.warnings:
        response["validation_warnings"] = [w.model_dump() for w in report.warnings]
    # a plan can run to completion with every step producing nothing: surface it
    flagged = [
        {"step_id": s["id"], "warnings": s["warnings"]} for s in steps if s.get("warnings")
    ]
    if flagged:
        response["step_warnings"] = flagged
    return response


def _resolve_arguments(
    arguments: dict[str, Any], outputs: dict[str, str], input_args: tuple[str, ...]
) -> dict[str, Any]:
    """Replace '$step_id' references with concrete output paths.

    Only dataset input arguments resolve references (validation rejects '$refs'
    anywhere else), so a value like predicate='$x' can never be rewritten into
    an unexpected path.
    """
    resolved: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in input_args and isinstance(value, list):
            value = [
                outputs[match.group(1)]
                if isinstance(item, str) and (match := REFERENCE.match(item)) else item
                for item in value
            ]
        if key in input_args and isinstance(value, str):
            match = REFERENCE.match(value)
            if match:
                value = outputs[match.group(1)]
        resolved[key] = value
    return resolved


def _resolve_sql_literals(
    arguments: dict[str, Any], resolved: dict[str, Any], outputs: dict[str, str]
) -> dict[str, Any]:
    """Resolve declared step references written as exact single-quoted SQL literals."""
    query = resolved.get("query")
    declarations = arguments.get("input_paths")
    if not isinstance(query, str) or not isinstance(declarations, list):
        return resolved
    for declared in declarations:
        if not isinstance(declared, str) or not (match := REFERENCE.fullmatch(declared)):
            continue
        path = outputs[match.group(1)].replace("'", "''")
        query = query.replace(f"'{declared}'", f"'{path}'")
    resolved["query"] = query
    return resolved


def _write_plan_manifest(
    plan: Plan,
    report: Any,
    steps: list[dict[str, Any]],
    outputs: dict[str, str],
    started: str,
    repair_context: dict[str, Any],
    failure: dict[str, Any] | None,
    last_produced_output: str | None,
) -> str | None:
    """Write beside the last output, or the first attempted output on failure."""
    if not outputs:
        return None
    from .. import __version__

    last_output = last_produced_output or list(outputs.values())[-1]
    manifest_path = f"{last_output}.plan.json"
    manifest = {
        "mapsmith_version": __version__,
        "plan_sha256": plan.sha256(),
        "goal": plan.goal,
        "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "executed": failure is None,
        "failure": failure,
        "failed_step": failure["step_id"] if failure else None,
        "repair": metadata(
            repair_context, executed=failure is None, failure=failure,
            manifest_path=manifest_path,
        ),
        "steps": [
            {
                **record,
                "comment": next(
                    (s.comment for s in plan.steps if s.id == record["id"] and s.comment),
                    None,
                ),
            }
            for record in steps
        ],
        "validation": {
            "warnings": [w.model_dump() for w in report.warnings],
            "notes": [n.model_dump() for n in report.notes],
        },
    }
    # Redacted whole, at the single exit point, rather than field by field.
    # This manifest never passes through ProvenanceRecord — it is a dict built
    # here — so the redaction applied to every record did not cover it, and
    # three of its fields carry model- or user-written text: `goal`, each step's
    # `comment`, and the `error` of a failed one. That last one was the sharp
    # case: the message refusing a credential quoted the credential. Redacting
    # here rather than on the three fields is deliberate — a field added later
    # is covered without anyone having to remember. `<output>.plan.json` is a
    # manifest like the others, and manifests are meant to be shared.
    from .. import workspace

    workspace.write_text_atomic(
        workspace.derived_path(last_output, ".plan.json", for_write=True),
        json.dumps(redact_secrets(manifest), indent=2, ensure_ascii=False),
    )
    return manifest_path
