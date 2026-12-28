"""Run a pinned commit on one or two disposable, trusted Boat guests.

--new starts billable guests and stops them on exit. --guests uses existing
disposable guests and leaves their lifecycle to their owner. Two guests also
exercise a loopback-only S3 gateway over private SSH forwards.
"""

import argparse
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOAT = ["boat", "--no-update", "--json"]
GATEWAY = "versitygw_v1.12.0_Linux_x86_64"
GATEWAY_SHA = "15b44981a0e50e3c96eaa44c416b396a12122fe3f625e71f2db1c26cf36d508e"


def parallel(function, items):
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(function, items))


def guest_id(value):
    if not re.fullmatch(r"bx_[a-zA-Z0-9_-]+", value):
        raise ValueError("expected a Boat sandbox ID")
    return value


def stop_process(process):
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


class Lab:
    def __init__(self, sha):
        self.revision = sha
        self.run = "astra-" + secrets.token_hex(8)
        self.work = "/home/user/" + self.run
        self.envfile = "/dev/shm/" + self.run
        self.output = ROOT / "test-results" / self.run
        self.output.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.deadline = time.monotonic() + 3300
        self.owned = []

    def call(self, *args, timeout=60, data=None, log=None):
        seconds = min(timeout, self.deadline - time.monotonic())
        if seconds <= 0:
            raise TimeoutError("55-minute controller deadline")
        with contextlib.ExitStack() as stack:
            out = stack.enter_context((self.output / log).open("wb")) if log else subprocess.PIPE
            proc = subprocess.Popen(
                [*BOAT, *args],
                stdout=out,
                stderr=subprocess.STDOUT if log else None,
                stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                body, _ = proc.communicate(data, timeout=seconds)
            finally:
                stop_process(proc)
            if proc.returncode:
                raise RuntimeError(
                    f"boat {args[0]} exited {proc.returncode}, see {log or self.output}"
                )
            return body

    def shell(self, vm, script, **options):
        return self.call(
            "ssh", vm, f"set -euo pipefail; umask 077; cd {self.work}; {script}", **options
        )

    def result(self, vm, script, *, log, timeout):
        # SSH can deliver stderr after the final stdout write. Capture the
        # command's result on the guest before either stream crosses SSH.
        if not re.fullmatch(r"[a-z-]+\.log", log):
            raise ValueError("invalid stage log")
        path = f"test-results/{log}.stdout"
        self.shell(vm, f"({script}) > {path}", log=log, timeout=timeout)
        data = self.shell(vm, f"cat -- {path}")
        with (self.output / log).open("ab") as stream:
            stream.write(b"\n" + data)
        return data.decode().strip()

    def launch(self, count):
        # Tag every attempt so an interrupted response can be reconciled.
        for role in range(count):
            self.call(
                "new",
                "--type",
                "default",
                "--ttl",
                "3600",
                "--no-env",
                "--no-snapshots",
                "--label",
                "astra-run=" + self.run,
                "--name",
                f"{self.run}-{role}",
                timeout=120,
            )
            guests = self.find_owned()
            if len(guests) != role + 1:
                raise RuntimeError("could not reconcile guest launch")
            self.owned = guests
        return self.owned

    def find_owned(self):
        data = subprocess.check_output(
            [*BOAT, "list", "--label", "astra-run=" + self.run], timeout=20
        )
        return [guest_id(g["id"]) for g in json.loads(data)["sandboxes"]]

    def stop_owned(self):
        # Cleanup has its own small budget after the main deadline.
        owned = set(self.owned)
        with contextlib.suppress(subprocess.SubprocessError, ValueError):
            owned.update(self.find_owned())
        outstanding = set(owned)
        for _ in range(2):
            for vm in sorted(outstanding):
                try:
                    subprocess.run(
                        [*BOAT, "stop", vm], timeout=30, check=True, stdout=subprocess.DEVNULL
                    )
                except (OSError, subprocess.SubprocessError):
                    continue
                outstanding.remove(vm)
        if outstanding:
            raise RuntimeError(f"could not stop guests {sorted(outstanding)}. Check boat list.")

    def verify(self, vm, archive, digest, extended=False):
        print(f"Testing {self.revision} on {vm}", flush=True)
        self.call("ssh", vm, f"umask 077; mkdir {self.work}")
        self.call("files", "put", vm, archive, f"{self.work}/source.tar")
        self.shell(
            vm,
            f"""
            echo '{digest}  source.tar' | sha256sum -c -
            test "$(git get-tar-commit-id < source.tar)" = {self.revision}
            tar xf source.tar
            bash scripts/boat-test.sh --probe
            export ASTRA_TEST_REVISION={self.revision} ASTRA_EXTENDED={int(extended)}
            timeout -k 30s 30m bash scripts/boat-test.sh
            sha256sum drift > test-results/drift.sha256
        """,
            timeout=1850,
            log=vm + ".log",
        )
        report = self.shell(vm, "cat test-results/benchmark-*.json")
        runs = json.loads(report)["runs"]
        if len(runs) != 24 or len({r["build"]["output"] for r in runs}) != 1:
            raise RuntimeError("incomplete or inconsistent fixture report")
        (self.output / f"{vm}.json").write_bytes(report)
        sha = self.shell(vm, "cat test-results/drift.sha256").split()[0].decode()
        if not re.fullmatch("[a-f0-9]{64}", sha):
            raise RuntimeError("invalid executable digest")
        return sha

    def retain_binary(self, vm, digest):
        dest = self.output / "drift-linux-x86_64"
        self.call("files", "get", vm, f"{self.work}/drift", dest, timeout=90)
        dest.chmod(0o600)
        if (
            dest.stat().st_size > 32 << 20
            or hashlib.sha256(dest.read_bytes()).hexdigest() != digest
        ):
            raise RuntimeError("retrieved executable differs from verified build")

    def measurements(self, guests, digest):
        def measure(item):
            vm, name, script = item
            data = self.shell(vm, "timeout -k 15s 10m python3 scripts/" + script, timeout=640)
            report = json.loads(data)
            if report["binary_sha256"] != digest:
                raise RuntimeError(f"unexpected build in {name}")
            (self.output / f"{name}.json").write_bytes(data)

        a, b = guests
        parallel(
            measure,
            [
                (a, "large", "large_fixture.py ./drift"),
                (b, "sparse", "sparse_fixture.py ./drift"),
                (b, "exploration", "exploration_fixture.py ./drift --compare"),
            ],
        )

    def selfhost(self, guests, activate):
        a, b = guests
        prefix = f"s3://astra-lab/selfhost/{self.run}"
        setup = (
            activate + f'export DRIFT_STORE={prefix} DRIFT_S3_BRIDGE="$PWD/store/s3_bridge.py"; '
        )

        def stage(vm, action, *pins):
            print(f"Self-host {action}", flush=True)
            command = f"bash scripts/boat-selfhost.sh {action} {self.revision} " + " ".join(pins)
            log = f"selfhost-{action}.log"
            result = self.result(vm, setup + command, log=log, timeout=420)
            if not re.fullmatch("[a-f0-9]{64}", result):
                raise RuntimeError(f"expected exactly one commit ID from {action}")
            return result

        base = stage(a, "seed")
        proposed = stage(b, "build", base)
        approved = stage(a, "accept", base, proposed)
        if stage(b, "verify", base, approved) != approved:
            raise RuntimeError("peer verified a different self-host commit")
        return {"source": base, "candidate": proposed, "published": approved}

    def storage_check(self, vm, port):
        print("Checking storage through the private peer tunnel", flush=True)
        # Start with an empty environment and require this run's exact endpoint
        # before allowing the SDK to initialize. Keep failed reports in the log.
        command = f"""env -i PATH=/usr/bin:/bin HOME=/nonexistent /bin/bash -eu -c '
            source "{self.envfile}"
            [[ "$AWS_ENDPOINT_URL_S3" == http://127.0.0.1:{port} &&
               "$AWS_ACCESS_KEY_ID" == astra-lab && "$AWS_SECRET_ACCESS_KEY" =~ ^[a-f0-9]{{48}}$ &&
               "$AWS_CONFIG_FILE" == /dev/null && "$AWS_SHARED_CREDENTIALS_FILE" == /dev/null &&
               "$AWS_EC2_METADATA_DISABLED" == true && "$NO_PROXY" == 127.0.0.1 ]] || {{
                echo "Invalid private lab storage configuration" >&2
                exit 1
            }}
            if ! report=$(timeout -k 5s 90s .venv/bin/python3 -I -B scripts/astra_storage_check.py \
                --s3-scratch s3://astra-lab/preflight/{self.run} --write-scratch); then
                echo "$report" >&2
                exit 1
            fi
            echo "$report"
        '"""
        data = self.result(vm, command, log="storage-check.log", timeout=110)
        report = json.loads(data)
        if (
            not isinstance(report, dict)
            or report.get("ok") is not True
            or report.get("step") != "complete"
        ):
            raise RuntimeError("incomplete S3 preflight, see storage-check.log")
        (self.output / "storage-check.json").write_text(data + "\n")

    def shared(self, guests, extended=False):
        a, b = guests
        with socket.socket() as local:
            local.bind(("127.0.0.1", 0))
            port = local.getsockname()[1]
        config = (
            f"export AWS_ACCESS_KEY_ID=astra-lab AWS_SECRET_ACCESS_KEY={secrets.token_hex(24)}\n"
            "export AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true\n"
            "export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null\n"
            f"export AWS_ENDPOINT_URL_S3=http://127.0.0.1:{port} NO_PROXY=127.0.0.1\n"
        )
        envfile = self.envfile
        activate = f"source .venv/bin/activate; source {envfile}; "
        with contextlib.ExitStack() as resources:

            def prepare(vm):
                self.shell(
                    vm,
                    "python3 -m venv .venv; .venv/bin/pip install -q mfusepy==3.2.0 boto3==1.45.8",
                    timeout=180,
                    log=vm + "-pip.log",
                )
                self.shell(vm, f"set -C; cat > {envfile}", data=config.encode())

            for vm in guests:
                resources.callback(self.cleanup, "ssh", vm, f"rm -f -- {envfile}")
            parallel(prepare, guests)
            self.shell(
                a,
                f"""
                curl -fsSL --retry 2 --max-time 120 --proto '=https' --proto-redir '=https' \
                  https://github.com/versity/versitygw/releases/download/v1.12.0/{GATEWAY}.tar.gz -o gateway.tgz
                echo '{GATEWAY_SHA}  gateway.tgz' | sha256sum -c -
                tar xzf gateway.tgz
                mkdir data
                {GATEWAY}/versitygw --version
            """,
                timeout=180,
                log="gateway.log",
            )
            process = json.loads(
                self.call(
                    "exec",
                    "--detach",
                    a,
                    f"cd {self.work} && source {envfile} && "
                    "export ROOT_ACCESS_KEY_ID=$AWS_ACCESS_KEY_ID ROOT_SECRET_ACCESS_KEY=$AWS_SECRET_ACCESS_KEY && "
                    f"exec timeout -k 5s 20m {GATEWAY}/versitygw -p 127.0.0.1:{port} "
                    "--max-connections 32 --max-requests 64 --ingress-bandwidth-limit 50MiB "
                    "--egress-bandwidth-limit 50MiB posix $PWD/data",
                )
            )
            resources.callback(self.cleanup, "exec", "--kill", str(int(process["pid"])), a)
            for vm in guests:
                log = resources.enter_context((self.output / f"{vm}-tunnel.log").open("wb"))
                tunnel = subprocess.Popen(
                    [
                        *BOAT,
                        "forward",
                        vm,
                        "--remote",
                        str(port),
                        "--local",
                        str(port),
                        "--bind",
                        "127.0.0.1",
                        *(["--reverse"] if vm == b else []),
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                resources.callback(stop_process, tunnel)
            # A private endpoint must answer from both machines before use.
            parallel(
                lambda vm: self.shell(
                    vm,
                    f"curl -sS --retry 12 --retry-delay 1 --retry-connrefused "
                    f"--max-time 5 -o /dev/null http://127.0.0.1:{port}",
                ),
                guests,
            )
            self.shell(
                a,
                activate
                + """python3 -c 'import boto3; boto3.client("s3").create_bucket(Bucket="astra-lab")'
                       timeout -k 10s 3m python3 tests/live_mount.py ./drift --s3-scratch s3://astra-lab/pair
                       """,
                timeout=210,
                log="shared-mount.log",
            )
            output = (self.output / "shared-mount.log").read_text()
            uri = re.search(r"s3://astra-lab/pair/run-[0-9a-f]{32}", output)[0]

            def peer(vm):
                role = "a" if vm == a else "b"
                log = f"peer-{role}.log"
                result = self.result(
                    vm,
                    activate + f"timeout -k 10s 8m python3 tests/two_clients.py ./drift "
                    f"--role {role} --store {uri} --workflows",
                    timeout=510,
                    log=log,
                )
                return json.loads(result.splitlines()[-1])

            peers = parallel(peer, guests)
            check_peers(peers)
            if extended:
                self.storage_check(b, port)
                proof = self.selfhost(guests, activate)
                (self.output / "selfhost.json").write_text(json.dumps(proof, indent=2) + "\n")
            return peers

    @staticmethod
    def cleanup(*args):
        subprocess.run([*BOAT, *args], check=True, timeout=30, stdout=subprocess.DEVNULL)


def check_peers(peers):
    expected = ("base", "binary_sha256", "winning_commit", "main", "rescue", "integrated")
    if (
        len(peers) != 2
        or [p["peer"] for p in peers] != ["a", "b"]
        or sorted(p["race_status"] for p in peers) != [0, 3]
    ):
        raise RuntimeError("inconsistent race outcomes")
    winner = next(p["peer"] for p in peers if p["race_status"] == 0)
    if any(p["winner"] != winner for p in peers):
        raise RuntimeError("inconsistent race winner")
    for name in expected:
        value = peers[0][name]
        if not re.fullmatch("[0-9a-f]{64}", value) or value != peers[1][name]:
            raise RuntimeError(f"peers disagree on {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    owner = parser.add_mutually_exclusive_group(required=True)
    owner.add_argument("--new", type=int, choices=[1, 2], help="create and stop billable guests")
    owner.add_argument("--guests", nargs="+", type=guest_id, help="existing disposable guests")
    parser.add_argument("--revision", required=True, help="full trusted local Git commit ID")
    parser.add_argument("--live-mounts", action="store_true",
                        help="exercise two Linux FUSE mounts and the controller's native Mac drive")
    parser.add_argument(
        "--extended",
        action="store_true",
        help="with two guests, add native, sparse, large-file, S3 preflight and cross-build tests",
    )
    args = parser.parse_args()
    if args.live_mounts and (args.new != 2 or sys.platform != "darwin"):
        parser.error("--live-mounts requires a Mac controller and --new 2")
    if args.extended and (args.new or len(args.guests)) != 2:
        parser.error("--extended requires exactly two guests")
    if args.guests and not (
        1 <= len(args.guests) <= 2 and len(set(args.guests)) == len(args.guests)
    ):
        parser.error("supply one or two distinct sandbox IDs")
    if not re.fullmatch("[a-f0-9]{40}", args.revision):
        parser.error("expected a full SHA-1 Git commit")
    lab = Lab(args.revision)
    print(f"Results in {lab.output}", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "source.tar"
        subprocess.run(
            ["git", "archive", "--format=tar", f"--output={archive}", args.revision],
            cwd=ROOT,
            check=True,
        )
        if archive.stat().st_size > 16 << 20:
            raise RuntimeError("source export exceeds the 16 MiB lab limit")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        result = {"revision": args.revision, "archive_sha256": digest, "passed": False}
        try:
            vms = args.guests or lab.launch(args.new)
            hashes = parallel(
                lambda vm: lab.verify(vm, archive, digest, args.extended and vm == vms[1]), vms
            )
            if len(set(hashes)) != 1:
                raise RuntimeError("different native binary hashes")
            result.update(guests=vms, binary_sha256=hashes[0])
            if args.extended:
                lab.retain_binary(vms[0], hashes[0])
                lab.measurements(vms, hashes[0])
            if len(vms) == 2:
                result["peers"] = lab.shared(vms, args.extended)
                if args.extended:
                    result["storage_check"] = json.loads(
                        (lab.output / "storage-check.json").read_text()
                    )
                    result["selfhost"] = json.loads((lab.output / "selfhost.json").read_text())
                if result["peers"][0]["binary_sha256"] != hashes[0]:
                    raise RuntimeError("peer binary differs from verified build")
                if args.live_mounts:
                    sys.path.insert(0, str(ROOT / "scripts"))
                    from boat_drives import exercise
                    result["live_mounts"] = exercise(lab, vms, BOAT, stop_process)
            result["passed"] = True
        finally:
            try:
                (lab.output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
            finally:
                if args.new:
                    lab.stop_owned()
    print(f"Passed {lab.revision} on {len(vms)} guest(s).")


if __name__ == "__main__":
    main()
