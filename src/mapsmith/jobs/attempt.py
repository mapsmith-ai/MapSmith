"""Child entry point: execute and seal one durable attempt, never publish it."""

import json
import sys
import traceback
from pathlib import Path

from ..plans.runner import (
    execute_request,
    public_result,
    required_success_paths,
    seal_partial_attempt,
)
from .artifacts import seal_attempt
from .context import JobCancelled, JobContext
from .models import Claim


def run_attempt(spec_path: str) -> int:
    document = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    claim = Claim(**document["claim"])
    from ..runtime import prepare_runtime

    prepare_runtime()
    root = Path(spec_path).parent
    context = JobContext(claim, ipc_dir=str(root / "ipc"))
    try:
        raw = execute_request(claim, context)
        cancelled = bool(raw.get("cancelled"))
        succeeded = bool(raw.get("executed")) and not cancelled
        if succeeded:
            result = public_result(claim, raw)
            seal_attempt(claim, result, required_paths=required_success_paths(claim, raw))
        else:
            seal_partial_attempt(claim, raw)
        return 3 if cancelled else 0 if succeeded else 2
    except JobCancelled:
        raw = {"executed": False, "cancelled": True, "reason": "job cancelled"}
        seal_partial_attempt(claim, raw)
        return 3
    except Exception:
        from ..provenance import redact_secrets

        diagnostics = redact_secrets(traceback.format_exc(limit=32))[-65536:]
        (root / "diagnostics.txt").write_text(diagnostics, encoding="utf-8")
        raise


def main() -> None:
    raise SystemExit(run_attempt(sys.argv[1]))


if __name__ == "__main__":
    main()
