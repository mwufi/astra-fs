"""Profile Git status on the synthetic labs_monorepo fixture through Linux FUSE.

DRIFT_BIN="$PWD/drift" python3 -IB tests/bench_linux_git.py --trials 3 [--profile]
Add --modes snapshot preload to compare the same pin with and without warmup.
By default modes in a trial share one gateway. --fresh-gateway starts a separate
process before each mount, resetting native readers and frames. Host caches stay
intact. The gateway starts outside the timer. Repeats keep the same mount.
First rows include mount_ms (launch to ready) and first_total_ms (mount + status).
mount_* traffic ends at readiness. Unprefixed counters cover only Git status.
requests counts payload requests, including each small-file batch once. With
--profile, http_requests includes metadata too. Index setup, profile markers
and final checksum verification are outside both timings. Fresh runs also
report first_total_* counts for mount + first status and index_* counters for
the intervening read-tree step. Checksum reads are excluded.
"""

import argparse
import contextlib
import hashlib
import json
import os
import select
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import labs_monorepo as lab

DEFAULT_MODES = ("live", "readonly", "uncached", "snapshot")
PINNED = ("uncached", "snapshot", "preload")
COUNTERS = (*lab.COUNTERS, "small_files", "small_batches")


def traffic(before, after):
    counts = {k: after.get(k, 0) - before.get(k, 0) for k in COUNTERS}
    counts["requests"] = counts["ranges"] + counts["whole_files"] + counts["small_batches"]
    return counts


def http_profile(sample, counts):
    calls = sample["calls"]
    lab.check(calls.pop("http_files", 0) == counts["requests"], "HTTP count mismatch")
    return dict(http_requests=calls.pop("http_requests", 0),
                http_ms=round(calls.pop("http_ns", 0) / 1e6, 2))


def verify(work, files):
    for path, data in files.items():
        actual = hashlib.sha256((work / path).read_bytes()).digest()
        lab.check(actual == hashlib.sha256(data).digest(), f"checksum mismatch: {path}")


def daemon(mode, output, trace, args):
    """Count libfuse callbacks and time the actual HTTP file requests."""
    os.environ["FUSE_LIBRARY_NAME"] = "fuse3"
    import mfusepy

    calls, opcodes = Counter(), Counter()

    # The ordinary writable mount already observes incoming fuse_in_header
    # opcodes. Leave the transport alone on unobserved read-only mounts.
    class Observed(lab.live.FuseRequests):
        def __setattr__(self, name, value):
            if name == "opcode" and value and value != 17:  # exclude STATFS markers
                opcodes[value] += 1
            super().__setattr__(name, value)

    wrap = mfusepy.FUSE._wrapper
    request = lab.live.astra.Gateway.request
    statfs = lab.live.Operations.statfs

    def counted(self, name, func, *rest, **kwargs):
        if name != "statfs":
            calls[name] += 1
        return wrap(self, name, func, *rest, **kwargs)

    def timed(self, method, target, **kwargs):
        calls["http_requests"] += 1
        if not ((method == "GET" and target.startswith("file?")) or
                (method == "POST" and target == "small")):
            return request(self, method, target, **kwargs)
        calls["http_files"] += 1
        start = time.perf_counter_ns()
        try:
            return request(self, method, target, **kwargs)
        finally:
            calls["http_ns"] += time.perf_counter_ns() - start

    def marker(ops, path):
        result = statfs(ops, path)
        with open(output, "a") as stream:
            print(json.dumps(dict(cpu=time.process_time_ns(), calls=calls, opcodes=opcodes)),
                  file=stream)
        opcodes.clear()
        calls.clear()
        return result

    # Control on the identical pin with just the metadata timeouts disabled.
    if mode == "uncached":
        init = mfusepy.FUSE.__init__

        def zero(self, *pos, **kwargs):
            kwargs.update(attr_timeout=0, entry_timeout=0, negative_timeout=0)
            init(self, *pos, **kwargs)

        mfusepy.FUSE.__init__ = zero
    if trace:
        lab.live.FuseRequests = Observed
        mfusepy.FUSE._wrapper = counted
        lab.live.astra.Gateway.request = timed
    lab.live.Operations.statfs = marker
    return lab.live.main(args)


@contextlib.contextmanager
def instrumented(gateway, mode, output, trace, pin):
    popen = subprocess.Popen
    options = dict(readonly=mode != "live")
    if mode in PINNED:
        # The mount fixture checks the ready message against this exact commit.
        options["pin"] = lab.live.astra.commit(pin)

    def launch(cmd, **kwargs):
        if len(cmd) > 2 and cmd[2] == ROOT / "scripts/astra_mount.py":
            cmd = [*cmd[:2], Path(__file__).resolve(), "daemon", mode, output,
                   str(int(trace)), *cmd[3:]]
            if mode == "preload":
                cmd.append("--preload-small")
        return popen(cmd, **kwargs)

    with contextlib.ExitStack() as stack:
        with patch.object(subprocess, "Popen", launch):
            start = time.perf_counter_ns()
            point = stack.enter_context(gateway.kernel(**options))
            mount_ns = time.perf_counter_ns() - start
        yield point, mount_ns


@contextlib.contextmanager
def isolated_gateway(gateway, batch_small):
    """Reuse the fixture store and pin, but give both daemon and meter a cold gateway."""
    root = gateway.root
    with tempfile.TemporaryDirectory(dir=root) as state:
        command = [
            sys.executable, "-IB", ROOT / "scripts/astra_gateway.py",
            "--bin", Path(os.environ["DRIFT_BIN"]).resolve(strict=True),
            "--store", root / "objects", "--auth-file", root / "clients.json",
            "--state", state, "--port", "0",
        ]
        if batch_small:
            command.append("--batch-small")
        with subprocess.Popen(command, cwd=root, env=lab.environment(root),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as child:
            try:
                lab.check(select.select([child.stdout], [], [], 30)[0], "gateway startup timed out")
                line = child.stdout.readline()
                lab.check(line, "gateway exited before startup")
                ready = json.loads(line)
                lab.check(ready["listen"] == "127.0.0.1" and ready["engine"] == "blood",
                          "expected local native gateway")
                url = f"http://127.0.0.1:{ready['port']}"
                with (
                    contextlib.closing(lab.live.astra.Gateway(url, root / "tokens/agent.token")) as api,
                    patch.dict(gateway.env, ASTRA_URL=url),
                    patch.object(gateway.lab, "api", api),
                ):
                    yield
            finally:
                child.terminate()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise
            lab.check(child.returncode == 0, "gateway shutdown failed")


def profile(gateway, env, meta, mode, trace, pin, files, *, fresh_gateway=False):
    output = gateway.root / (mode + ".jsonl")
    before_mount = gateway.lab.meter()
    if fresh_gateway:
        lab.check(not any(traffic({}, before_mount).values()), "gateway meter already warm")
    with instrumented(gateway, mode, output, trace, pin) as (point, mount_ns):
        ready = gateway.lab.meter()
        startup = traffic(before_mount, ready)
        if mode == "preload":
            lab.check(startup["small_batches"] == 1 and startup["small_files"] == len(files)
                      and startup["file_bytes"] == sum(map(len, files.values()))
                      and startup["requests"] == 1, "incomplete startup preload")
        work = point / "work"

        def marker():
            lab.run(env, sys.executable, "-IB", "-c", "import os,sys;os.statvfs(sys.argv[1])", point)
            return json.loads(output.read_text().splitlines()[-1])

        if trace:
            startup.update(http_profile(marker(), startup))
        lab.git(env, work, "read-tree", "HEAD", meta=meta)
        previous = marker()
        rows = []
        for step in ("first", "repeat", "repeat2"):
            before = gateway.lab.meter()
            start = time.perf_counter_ns()
            status = lab.git(env, work, "status", "--porcelain=v1", "--untracked-files=all", meta=meta)
            elapsed = time.perf_counter_ns() - start
            lab.check(status == "", f"unexpected status {status!r}")
            current = marker()
            after = gateway.lab.meter()
            counts = traffic(before, after)
            row = dict(mode=mode, step=step, ms=round(elapsed / 1e6, 2),
                       daemon_cpu_ms=round((current["cpu"] - previous["cpu"]) / 1e6, 2), **counts)
            if trace:
                row.update(http_profile(current, counts), callbacks=current["calls"],
                           opcodes=current["opcodes"])
            if fresh_gateway:
                row["fresh_gateway"] = True
            if step == "first":
                row.update({"mount_" + k: v for k, v in startup.items()})
                row.update(mount_ms=round(mount_ns / 1e6, 2),
                           first_total_ms=round((mount_ns + elapsed) / 1e6, 2))
                if fresh_gateway:
                    index = traffic(ready, before)
                    if trace:
                        index.update(http_profile(previous, index))
                    row.update({"index_" + k: v for k, v in index.items()})
                    for key in ("file_bytes", "requests", "http_requests"):
                        if key in row:
                            row["first_total_" + key] = startup[key] + row[key]
            rows.append(row)
            previous = current
        verify(work, files)
        return rows


def trial(modes, trace, fresh_gateway=False):
    with contextlib.ExitStack() as stack:
        gateway = lab.Mount()
        stack.callback(gateway.doCleanups)
        batch_small = "preload" in modes
        gateway.setUp(batch_small=batch_small)
        root = gateway.root
        env = lab.environment(root)
        source, meta = root / "source", root / "seed.git"
        work = source / "work"
        files = lab.fixture()
        for name, data in files.items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        lab.git(env, work, "init", "-q", "--template=", "-b", "main", meta=meta)
        lab.git(env, work, "add", "-A", meta=meta)
        lab.git(env, work, "commit", "-qm", "Synthetic package fixture", meta=meta)
        lab.drift(env, root, "push", source, "-b", "shots", "--base", gateway.lab.main)
        pin = gateway.lab.api.head("shots")
        for mode in modes:
            (meta / "index").unlink()
            with isolated_gateway(gateway, batch_small) if fresh_gateway else contextlib.nullcontext():
                rows = profile(gateway, env, meta, mode, trace, pin, files,
                               fresh_gateway=fresh_gateway)
            yield from rows


if __name__ == "__main__":
    if sys.argv[1:2] == ["daemon"]:
        sys.exit(daemon(*sys.argv[2:4], sys.argv[4] == "1", sys.argv[5:]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modes", choices=(*DEFAULT_MODES, "preload"), nargs="+",
                        default=DEFAULT_MODES)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--profile", action="store_true", help="trace FUSE and HTTP calls")
    parser.add_argument("--fresh-gateway", action="store_true",
                        help="start a cold native gateway process for each mount")
    args = parser.parse_args()
    for i in range(args.trials):
        for row in trial(args.modes[::-1] if i % 2 else args.modes, args.profile, args.fresh_gateway):
            print(json.dumps(dict(trial=i + 1, **row)), flush=True)
