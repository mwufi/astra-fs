"""Replay the independent three-way comparison on a single guest."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run

PROGRAMS = ("stable.py", "matched.py", "object_trace.py", "probes.py", "instrument.py", "syscalls.py")


def collect(boat, layer_boat, lab, vm, output, pins, hashes):
    print("Building pinned releases", flush=True)
    layer_boat.setup(lab, vm, output, pins, hashes)
    run.FILES = PROGRAMS
    scripts = run.upload(boat, lab, vm)
    scripts.update(layer_boat.upload(lab, vm, output))
    data = dict(
        pins=pins,
        archives=hashes,
        checks=run.checks(lab.output, run.PIN),
        scripts=scripts,
        gates=json.loads((lab.output / "gates.json").read_bytes()),
    )
    for name in ("object_trace", "matched"):
        print("Starting", name, flush=True)
        lab.shell(
            vm,
            f"ulimit -c 0; timeout -k 10s 480s env/bin/python -Bu lsvd_lab/{name}.py",
            log=name + ".log",
            timeout=500,
        )
        data[name] = boat.download(lab, vm, name + ".json")
        print("Completed", name, flush=True)
    (output / "comparison.json").write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    run.collect = collect
    run.main()
