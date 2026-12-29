"""Build from immutable Astra and LSVD pins on one disposable guest."""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PIN = "88d1e43d22865f479c72dfafa3c0c9fa40173926"
FILES = ("instrument.py", "probes.py", "study.py", "syscalls.py", "smoke.py")


def require(test, text):
    if not test:
        raise ValueError(text)


def checks(folder, pin):
    # The initialization marker in this pin adds one startup sync.
    require(
        pin == PIN and "identity and corruption checks passed" in (folder / "native.log").read_text(),
        "bad native gate",
    )
    checks = {}
    for label in ("test_astra_mount", "test_layer_client", "test_layer_mount", "strict"):
        m = re.search(
            r"^Ran (\d+) tests in [0-9.]+s\s+OK\s*\Z", (folder / (label + ".log")).read_text(), re.M
        )
        require(m and int(m[1]) > 0, "missing " + label)
        checks[label] = int(m[1])
    units = (folder / "native-unit.log").read_text()
    require("executed=3 passed=3 failed=0 skipped=0 refused=0" in units, "bad units")
    injected = (folder / "native-eio.log").read_text()
    for label in (
        "clean",
        "pwrite64:error=EIO:when=1",
        "pwrite64:error=EIO:when=2",
        "fsync:error=EIO:when=4",
    ):
        require(label + " passed with" in injected, "bad EIO")
    return checks


def stage(repo, output):
    # Keep all lab logs and intermediate files inside the private output directory.
    output.mkdir(mode=0o700)
    host = output / "host"
    host.mkdir()
    src = output / "host.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", f"--output={src}", PIN, "--", "scripts"], cwd=repo, check=True
    )
    subprocess.run(["tar", "xf", src, "-C", host], check=True)
    sys.path.insert(0, str(host / "scripts/lsvd_lab"))
    import boat
    import layer_boat

    boat.ROOT = repo
    layer_boat.checked = checks
    pins = {"baseline": PIN, "lsvd": boat.LSVD}
    hashes = layer_boat.prepare(output, pins)
    return boat, layer_boat, pins, hashes


def upload(boat, lab, vm):
    hashes = {}
    for file in FILES:
        src = HERE / file
        require(src.is_file() and not src.is_symlink(), "bad script")
        hashes[file] = boat.sha256(src)
        lab.call("files", "put", vm, src, f"{lab.work}/lsvd_lab/{file}")
    lab.shell(
        vm, "\n".join(f"echo '{h}  lsvd_lab/{name}' | sha256sum -c -" for name, h in hashes.items())
    )
    return hashes


def profile(boat, layer_boat, lab, vm, output):
    scripts = upload(boat, lab, vm)
    scripts.update(layer_boat.upload(lab, vm, output))
    commands = [
        'export PATH="$PWD/tool:$PATH" BLOOD_CPU=generic BLOOD_HOME="$PWD/profile-home"',
        "env/bin/python -IB lsvd_lab/instrument.py baseline/labs/layer profile",
        "(cd profile && blood build --release -o astra-layer)",
        "sha256sum baseline/labs/layer/astra-layer profile/astra-layer lsvd/liblsvd.so",
        "timeout 120 env/bin/python -B lsvd_lab/smoke.py",
        "timeout 120 env/bin/python -IB baseline/labs/layer/test_faults.py profile/astra-layer",
        "timeout 120 env/bin/python -IB baseline/tests/test_layer_faults.py --strict --bin profile/astra-layer",
    ]
    lab.shell(vm, "\n".join(commands), log="probes.log", timeout=480)
    logs = (lab.output / "probes.log").read_text()
    require(
        "Identical WALs" in logs and "fsync:error=EIO:when=4 passed" in logs and "OK" in logs,
        "bad probes",
    )
    binaries = dict(re.findall(r"^([0-9a-f]{64})  ([a-z0-9/.-]+)$", logs, re.M))
    require(len(binaries) == 3, "missing binary fingerprints")
    return {"scripts": scripts, "binaries": {f: h for h, f in binaries.items()}}


def measure(boat, lab, vm, name):
    filename = "calls.json" if name == "syscalls" else "study.json"
    lab.shell(
        vm,
        f"ulimit -c 0; timeout -k 10s 450s env/bin/python -Bu lsvd_lab/{name}.py --measure",
        log=name + ".log",
        timeout=480,
    )
    return boat.download(lab, vm, filename)


def collect(boat, layer_boat, lab, vm, output, pins, hashes):
    print("Building pinned releases", flush=True)
    layer_boat.setup(lab, vm, output, pins, hashes)
    print("Preparing the instrumented release", flush=True)
    metadata = profile(boat, layer_boat, lab, vm, output)
    metadata.update(
        pins=pins,
        archives=hashes,
        checks=checks(lab.output, PIN),
        gates=json.loads((lab.output / "gates.json").read_bytes()),
    )
    for name in ("syscalls", "study"):
        print("Starting", name, flush=True)
        metadata[name] = measure(boat, lab, vm, name)
        print("Completed", name, flush=True)
    (output / "evidence.json").write_text(json.dumps(metadata, indent=2) + "\n")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--new", action="store_true", required=True, help="start one billable guest")
    args = parser.parse_args()

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    output = args.output.resolve()
    boat, layer_boat, pins, hashes = stage(args.repo.resolve(strict=True), output)
    lab = boat.LAB(PIN)
    print("Results in", lab.output, flush=True)
    try:
        (vm,) = lab.launch(1)
        collect(boat, layer_boat, lab, vm, output, pins, hashes)
    finally:
        lab.stop_owned()
        require(not lab.find_owned(), "guest cleanup incomplete")
        print("Guest removed", flush=True)


if __name__ == "__main__":
    main()
