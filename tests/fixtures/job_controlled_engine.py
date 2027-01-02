"""A deterministic, process-controlled buffer binding used only by worker tests."""

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from mapsmith.errors import DomainValueError
from mapsmith.jobs.context import JobCancelled
from mapsmith.provenance import ProvenanceRecord
from mapsmith.verify import Check


def install():
    from mapsmith.plans.registry import BINDINGS

    BINDINGS["buffer_layer"] = replace(BINDINGS["buffer_layer"], loader=lambda: run)


def _watch(path: Path, pid: int):
    watcher = (
        "import os,signal,subprocess,sys,time;from pathlib import Path;"
        "path=Path(sys.argv[1]);pid=int(sys.argv[2]);"
        "deadline=time.monotonic()+30;"
        "\nwhile time.monotonic()<deadline:\n"
        "    if path.exists():\n"
        "        if os.name=='nt':\n"
        "            subprocess.run(['taskkill','/PID',str(pid),'/T','/F'],check=False)\n"
        "        else:\n"
        "            os.kill(pid,signal.SIGTERM)\n"
        "        break\n"
        "    time.sleep(0.02)\n"
    )
    subprocess.Popen(
        [sys.executable, "-c", watcher, str(path), str(pid)],
    )


def run(input_path: str, distance_meters: float, output_path: str):
    output = Path(output_path)
    mode = output.stem
    counter = Path(os.environ["MAPSMITH_WORKSPACE"]) / "calls.json"
    count = json.loads(counter.read_text())["count"] if counter.exists() else 0
    count += 1
    counter.write_text(json.dumps({"count": count}), encoding="utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)

    if mode == "crash" and count == 1:
        os._exit(91)
    if mode == "hang":
        output.with_suffix(".started").write_text(str(os.getpid()), encoding="utf-8")
        while True:
            time.sleep(60)
    if mode == "pause":
        workspace = Path(os.environ["MAPSMITH_WORKSPACE"])
        attempted = workspace / "pause-attempted"
        first_attempt = not attempted.exists()
        attempted.write_text("started", encoding="utf-8")
        if first_attempt:
            output.with_suffix(".started").write_text(str(os.getpid()), encoding="utf-8")
            while not (workspace / "pause.release").exists():
                time.sleep(0.05)
    if mode == "domain-error":
        raise DomainValueError("controlled domain failure")
    if mode == "error-with-path":
        raise DomainValueError(f"cannot write {output}")
    if mode == "cooperative-cancel":
        raise JobCancelled()

    if mode == "always-crash":
        os._exit(93)
    if mode == "orphan":
        code = (
            "import sys,time;from pathlib import Path;"
            "time.sleep(0.5);Path(sys.argv[1]).write_text('escaped')"
        )
        subprocess.Popen([sys.executable, "-c", code, str(output.with_suffix(".escaped"))])
        os._exit(94)

    shutil.copyfile(input_path, output)
    if mode == "write-then-fail":
        raise DomainValueError("controlled failure after output")
    if mode == "crash-after-output" and count == 1:
        os._exit(92)
    if mode == "seal-crash":
        _watch(output.parent / "seal.json", os.getpid())

    manifest = ProvenanceRecord(
        operation="buffer_layer",
        parameters={"input_path": input_path, "distance_meters": distance_meters, "output_path": str(output)},
        inputs=[],
        engine={"name": "controlled-fixture", "version": "1"},
        verification=[Check("x-mapsmith:fixture", True, "controlled output").as_dict()],
    ).finish().write_for(output)
    from pyproj.network import is_network_enabled

    return {
        "ran": True,
        "output": str(output),
        "provenance": str(manifest),
        "calls": count,
        "engine_used": f"proj_network={is_network_enabled()}",
    }
