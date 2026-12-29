"""Build a trusted Astra revision and real pinned LSVD for a disposable local-layer test."""

import argparse
import json
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

import boat
import layer_veto
from report import require

PIN = layer_veto.OLD
DEFAULT = "cd561f3a0a8b2d42cb3fbf3a498b34bbbbdd16c2"
PROGRAMS = ("layer_driver.py", "layer_workload.py", "layer_guest.py")
PARTS = ("crash", "single", "batch")
SUITES = ("test_astra_mount", "test_layer_client", "test_layer_mount")
FAULTS = ("clean", "pwrite64:error=EIO:when=1", "pwrite64:error=EIO:when=2", "fsync:error=EIO:when=3")


def checked(output, pin):
    """Keep counts and injected faults, omitting host paths and process output."""

    def log(name):
        return (output / (name + ".log")).read_text()

    native = "Layer protocol, readback, SYNC, SIGKILL, STOP and corruption checks passed"
    require(native in log("native").splitlines(), "missing native checks")
    checks = {"native": "passed"}
    for name in SUITES if pin == PIN else (*SUITES, "strict"):
        match = re.search(r"^Ran ([1-9][0-9]*) tests in [0-9.]+s\s+OK\s*\Z", log(name), re.M)
        require(match, "incomplete checks for " + name)
        checks[name] = int(match[1])
    if pin != PIN:
        match = re.search(
            r"executed=([1-9][0-9]*) passed=\1 failed=0 skipped=0 refused=0", log("native-unit")
        )
        require(match, "incomplete native unit checks")
        checks["native-unit"] = int(match[1])
        observed = re.findall(
            r"^(\S+) passed with \d+ publication calls, no base pread, replay checked$",
            log("native-eio"),
            re.M,
        )
        require(observed == list(FAULTS), "missing native syscall fault")
        checks["native-eio"] = observed
    return checks


def prepare(folder, pins):
    """Finish all Git and working-tree reads before starting a billable guest."""
    hashes = boat.package(folder, pins)
    for name in (*PROGRAMS, "layer_veto.py"):
        path = boat.HERE / name
        require(path.is_file() and not path.is_symlink(), "expected regular guest script")
        shutil.copyfile(path, folder / name)
    if pins["baseline"] == PIN:
        return hashes
    path = folder / "control.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", f"--output={path}", PIN, "--", "labs/layer"],
        cwd=boat.ROOT,
        check=True,
        timeout=45,
    )
    return hashes


def gates(lab, vm, folder):
    """Refuse to time a revised layer before checking the original rollback defect."""
    path = folder / "control.tar"
    script = folder / "layer_veto.py"
    hashes = {"control.tar": boat.sha256(path), "lsvd_lab/layer_veto.py": boat.sha256(script)}
    for name, source in zip(hashes, (path, script), strict=True):
        lab.call("files", "put", vm, source, f"{lab.work}/{name}")
    commands = [f"echo '{sha}  {name}' | sha256sum -c -" for name, sha in hashes.items()]
    commands += [
        f'test "$(git get-tar-commit-id < control.tar)" = {PIN}',
        "mkdir control && tar xf control.tar -C control",
        'export PATH="$PWD/tool:$PATH" BLOOD_HOME="$PWD/control-home" BLOOD_CPU=generic',
        "(cd control/labs/layer && blood build --release -o astra-layer)",
        "timeout 120 env/bin/python -B lsvd_lab/layer_veto.py --source baseline "
        "--control control/labs/layer/astra-layer --output veto.json",
    ]
    lab.shell(vm, "\n".join(commands), log="veto.log", timeout=250)
    result = boat.download(lab, vm, "veto.json")
    layer_veto.validate(result)
    tests = {
        "native-unit": 'export PATH="$PWD/tool:$PATH" BLOOD_HOME="$PWD/layer-home" BLOOD_CPU=generic; '
        "cd baseline/labs/layer && blood test --release --engine native",
        "native-eio": "command -v strace >/dev/null || sudo -n env DEBIAN_FRONTEND=noninteractive "
        "apt-get install -y --no-install-recommends strace; "
        "env/bin/python -IB baseline/labs/layer/test_faults.py baseline/labs/layer/astra-layer",
        "strict": "env/bin/python -IB baseline/tests/test_layer_faults.py --strict "
        "--bin baseline/labs/layer/astra-layer",
    }
    for label, command in tests.items():
        lab.shell(vm, command, log=label + ".log", timeout=240)
    strict = (lab.output / "strict.log").read_text()
    require("Ran " in strict and "OK" in strict and "skipped" not in strict, "incomplete strict checks")
    return {"files": hashes, "results": result, "passed": list(tests)}


def setup(lab, vm, folder, pins, hashes):
    lab.call("ssh", vm, f"umask 077; mkdir {lab.work}")
    commands = []
    for label, expected in hashes.items():
        name = label + ".tar"
        lab.call("files", "put", vm, folder / name, f"{lab.work}/{name}", timeout=120)
        commands.append(f"echo '{expected}  {name}' | sha256sum -c -")
        if label == "harness":
            commands.append(f"tar xf {name}")
        else:
            commands.extend(
                [
                    f'test "$(git get-tar-commit-id < {name})" = {pins[label]}',
                    f"mkdir {label} && tar xf {name} -C {label}",
                ]
            )
    commands.extend(
        [
            "bash lsvd_lab/setup.sh baseline",
            'export PATH="$PWD/tool:$PATH" BLOOD_HOME="$PWD/layer-home" BLOOD_CPU=generic',
            "(cd baseline/labs/layer && blood build --release -o astra-layer)",
            "sha256sum baseline/labs/layer/astra-layer",
        ]
    )
    lab.shell(vm, "\n".join(commands), log="build.log", timeout=900)
    environment = (
        'DRIFT_TEST_FUSE=1 DRIFT_BIN="$PWD/baseline/drift" '
        'ASTRA_LAYER_BIN="$PWD/baseline/labs/layer/astra-layer"'
    )
    for name in SUITES:
        lab.shell(
            vm,
            f"{environment} timeout 200 env/bin/python -IB baseline/tests/{name}.py",
            log=f"{name}.log",
            timeout=220,
        )
    lab.shell(
        vm,
        "timeout 120 env/bin/python -IB baseline/labs/layer/test_layer.py baseline/labs/layer/astra-layer",
        log="native.log",
        timeout=150,
    )
    if pins["baseline"] != PIN:
        passed = gates(lab, vm, folder)
        (lab.output / "gates.json").write_text(json.dumps(passed, indent=2) + "\n")
    checked(lab.output, pins["baseline"])


def upload(lab, vm, folder):
    programs = {}
    for name in PROGRAMS:
        path = folder / name
        require(path.is_file() and not path.is_symlink(), "expected regular guest script")
        programs[name] = boat.sha256(path)
        lab.call("files", "put", vm, path, f"{lab.work}/lsvd_lab/{name}")
    lab.shell(
        vm,
        "\n".join(
            f"echo '{digest}  lsvd_lab/{name}' | sha256sum -c -" for name, digest in programs.items()
        ),
    )
    return programs


def collect(lab, vm, pins, hashes, folder):
    programs = upload(lab, vm, folder)
    data = {"revisions": pins, "archive_sha256": hashes, "program_sha256": programs, "starts": {}}
    data["preflight"] = checked(lab.output, pins["baseline"])
    if pins["baseline"] != PIN:
        data["gates"] = json.loads((lab.output / "gates.json").read_bytes())
    for part, timeout in zip(PARTS, (600, 300, 1500), strict=True):
        print("Starting", part, flush=True)
        dest = f"layer-{part}.json"
        lab.shell(
            vm,
            f"ulimit -c 0; timeout -k 10s {timeout} env/bin/python -Bu "
            f"lsvd_lab/layer_guest.py {part} {dest}",
            log=part + ".log",
            timeout=timeout + 30,
        )
        raw = boat.download(lab, vm, dest)
        for key in ("system", "binaries", "image_bytes"):
            require(data.setdefault(key, raw[key]) == raw[key], f"run differs in {key}")
        data["starts"][part] = raw["started_utc"]
        data[part] = raw[part]
        print("Downloaded", part, flush=True)
    result = lab.output / "layer.json"
    result.write_text(json.dumps(data, indent=2) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--new",
        action="store_true",
        required=True,
        help="launch and stop one billable, disposable Boat guest",
    )
    parser.add_argument("--revision", type=boat.revision, default=DEFAULT)
    pin = parser.parse_args().revision
    pins = {"lsvd": boat.LSVD, "baseline": pin}

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        hashes = prepare(folder, pins)
        lab = boat.LAB(pin)
        print("Results in", lab.output, flush=True)
        try:
            (vm,) = lab.launch(1)
            setup(lab, vm, folder, pins, hashes)
            result = collect(lab, vm, pins, hashes, folder)
        finally:
            lab.stop_owned()
            if lab.find_owned():
                raise RuntimeError("check boat list for guests with this run label")
            print("Guest removed.", flush=True)
    import layer_report

    print(layer_report.markdown(json.loads(result.read_bytes())))


if __name__ == "__main__":
    main()
