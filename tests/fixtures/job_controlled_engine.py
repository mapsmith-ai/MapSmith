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
        "            subprocess.run(['taskkill','/PID',str(pid),'/F'],check=False)\n"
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
    counter = output.parents[5] / "calls.json"
    count = json.loads(counter.read_text())["count"] if counter.exists() else 0
    count += 1
    counter.write_text(json.dumps({"count": count}), encoding="utf-8")

    if mode == "crash" and count == 1:
        os._exit(91)
    if mode == "hang":
        output.with_suffix(".started").write_text(str(os.getpid()), encoding="utf-8")
        while True:
            time.sleep(60)
    if mode == "domain-error":
        raise DomainValueError("controlled domain failure")
    if mode == "cooperative-cancel":
        raise JobCancelled()

    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(input_path, output)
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
    return {"ran": True, "output": str(output), "provenance": str(manifest), "calls": count}
