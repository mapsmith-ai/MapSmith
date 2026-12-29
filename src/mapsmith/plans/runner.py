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
