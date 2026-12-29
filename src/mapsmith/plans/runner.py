"""Execution and result normalization shared by synchronous MCP and durable workers."""

from __future__ import annotations

from typing import Any

from .models import Plan, PlanStep, RepairRequest


def execute_request(claim, context) -> dict[str, Any]:
    from . import executor

    if claim.operation == "execute_plan":
        plan = Plan.model_validate(claim.request["plan"])
        raw_repair = claim.request.get("repair")
        repair = RepairRequest.model_validate(raw_repair) if raw_repair else None
        return executor.execute(plan, repair, context=context)
    plan = Plan(
        goal=f"single operation: {claim.operation}",
        steps=[PlanStep(id="step", operation=claim.operation, arguments=claim.request)],
    )
    return executor.execute(plan, context=context)


def public_result(claim, result: dict[str, Any]) -> dict[str, Any]:
    if claim.operation == "execute_plan":
        return result
    if not result.get("executed") and "validation" in result:
        return {
            "ran": False,
            "operation": claim.operation,
            "reason": result["reason"],
            "errors": [
                {"code": issue["code"], "message": issue["message"]}
                for issue in result["validation"]["errors"]
            ],
        }
    step = result["steps"][0] if result.get("steps") else {}
    flat = {key: value for key, value in step.items() if key not in {"id", "operation"}}
    response = {
        "ran": result.get("executed", False),
        "operation": claim.operation,
        **flat,
    }
    if result.get("cancelled"):
        response["cancelled"] = True
        response["reason"] = "job cancelled"
    elif not result.get("executed"):
        response["reason"] = result.get("reason", "operation failed")
    return response


def required_success_paths(claim, result: dict[str, Any]) -> list[str]:
    from ..jobs.artifacts import _reservations

    rows = _reservations(claim)
    required = []
    for logical, final, template, kind in rows:
        if kind == "output" or (
            kind == "sidecar"
            and logical.endswith(".provenance.json")
            and not logical.endswith(".failed.provenance.json")
        ):
            required.append(logical)
    manifest = result.get("plan_manifest")
    if manifest:
        for logical, final, template, kind in rows:
            staged = template.replace("{attempt}", str(claim.attempt))
            if staged == manifest:
                required.append(logical)
                break
    return required


def _journal_records(claim) -> list[dict[str, Any]]:
    import json

    from ..jobs.artifacts import safe_attempt_root

    directory = safe_attempt_root(claim.workspace, claim.job_id, claim.attempt) / "journal"
    records = {}
    if directory.is_dir():
        for path in directory.glob("*.json"):
            records[path.stem] = json.loads(path.read_text(encoding="utf-8"))
    if claim.operation == "execute_plan":
        order = [step["id"] for step in claim.request["plan"]["steps"]]
        return [records[step] for step in order if step in records]
    return list(records.values())


def _repair_context(claim, plan):
    from .repair import prepare

    raw = claim.request.get("repair") if claim.operation == "execute_plan" else None
    repair = RepairRequest.model_validate(raw) if raw else None
    return prepare(repair, plan)


def seal_partial_attempt(claim, result: dict[str, Any]):
    from ..jobs.artifacts import _reservations, seal_attempt
    from .executor import _write_plan_manifest

    records = _journal_records(claim)
    rows = _reservations(claim)
    allowed: list[str] = []
    required: list[str] = []
    for record in records:
        staged = record.get("output")
        matching = [
            row for row in rows
            if row[3] == "output" and row[2].replace("{attempt}", str(claim.attempt)) == staged
        ]
        if len(matching) != 1:
            from ..jobs.models import JobError

            raise JobError("ATTEMPT_INCOMPLETE", "a completed step has no unique output reservation")
        logical = matching[0][0]
        allowed.extend((logical, logical + ".provenance.json"))
        required.extend((logical, logical + ".provenance.json"))

    if claim.operation == "execute_plan" and records:
        from .models import ValidationReport

        plan = Plan.model_validate(claim.request["plan"])
        clean = [
            {key: value for key, value in record.items() if not key.startswith("_") and key != "output_sha256"}
            for record in records
        ]
        outputs = {
            record["id"]: record.get("attempted_output")
            for record in clean
            if record.get("attempted_output")
        }
        started = records[0].get("_started_at")
        if started is None:
            from datetime import UTC, datetime

            started = datetime.now(UTC).isoformat()
        failure = result.get("failed_step")
        if failure is None:
            completed = {record["id"] for record in clean}
            interrupted = next(
                step["id"] for step in claim.request["plan"]["steps"] if step["id"] not in completed
            )
            failure = {
                "step_id": interrupted,
                "error": result.get("reason", "durable execution interrupted"),
                "kind": "cancelled" if result.get("cancelled") else "runtime",
            }
        result["failed_step"] = failure
        manifest = _write_plan_manifest(
            plan,
            ValidationReport(valid=True),
            clean,
            outputs,
            started,
            _repair_context(claim, plan),
            failure,
            records[-1].get("output"),
        )
        result["plan_manifest"] = manifest
        result["steps"] = clean
        result["plan_sha256"] = plan.sha256()
        for logical, final, template, kind in rows:
            if template.replace("{attempt}", str(claim.attempt)) == manifest:
                allowed.append(logical)
                required.append(logical)
                break

    failed_step = result.get("failed_step") or {}
    step_id = failed_step.get("step_id") if isinstance(failed_step, dict) else None
    if claim.operation == "execute_plan" and step_id:
        step = next(
            step for step in claim.request["plan"]["steps"] if step["id"] == step_id
        )
        from .registry import BINDINGS

        output_arg = BINDINGS[step["operation"]].output_arg
        if output_arg and step["arguments"].get(output_arg):
            allowed.append(step["arguments"][output_arg] + ".failed.provenance.json")

    public = public_result(claim, result)
    return seal_attempt(
        claim,
        public,
        required_paths=required,
        allowed_paths=allowed,
    )
