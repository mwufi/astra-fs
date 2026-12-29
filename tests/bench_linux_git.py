"""Profile Git status on the synthetic labs_monorepo fixture through Linux FUSE.

DRIFT_BIN="$PWD/drift" python3 -IB tests/bench_linux_git.py --trials 3 [--profile]
"""

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import labs_monorepo as lab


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
        if not target.startswith("file?"):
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
def instrumented(gateway, mode, output, trace):
    popen = subprocess.Popen
    pin = gateway.lab.api.head("shots")

    def launch(cmd, **kwargs):
        if len(cmd) > 2 and cmd[2] == ROOT / "scripts/astra_mount.py":
            cmd = [*cmd[:2], Path(__file__).resolve(), "daemon", mode, output,
                   str(int(trace)), *cmd[3:]]
            if mode in ("snapshot", "uncached"):
                cmd += ["--pin", pin]
        return popen(cmd, **kwargs)

    with contextlib.ExitStack() as stack:
        with patch.object(subprocess, "Popen", launch):
            point = stack.enter_context(gateway.kernel(readonly=mode != "live"))
        yield point


def profile(gateway, env, meta, mode, trace):
    output = gateway.root / (mode + ".jsonl")
    with instrumented(gateway, mode, output, trace) as point:
        work = point / "work"
        lab.git(env, work, "read-tree", "HEAD", meta=meta)

        def marker():
            lab.run(env, sys.executable, "-IB", "-c", "import os,sys;os.statvfs(sys.argv[1])", point)
            return json.loads(output.read_text().splitlines()[-1])

        previous = marker()
        for step in ("first", "repeat", "repeat2"):
            before = gateway.lab.meter()
            start = time.perf_counter_ns()
            status = lab.git(env, work, "status", "--porcelain=v1", "--untracked-files=all", meta=meta)
            elapsed = time.perf_counter_ns() - start
            lab.check(status == "", f"unexpected status {status!r}")
            current = marker()
            after = gateway.lab.meter()
            traffic = {k: after.get(k, 0) - before.get(k, 0) for k in lab.COUNTERS}
            row = dict(mode=mode, step=step, ms=round(elapsed / 1e6, 2),
                       daemon_cpu_ms=round((current["cpu"] - previous["cpu"]) / 1e6, 2), **traffic)
            if trace:
                calls = current["calls"]
                lab.check(calls.pop("http_files", 0) == traffic["ranges"], "HTTP count mismatch")
                row.update(http_ms=round(calls.pop("http_ns", 0) / 1e6, 2), callbacks=calls,
                           opcodes=current["opcodes"])
            yield row
            previous = current


def trial(modes, trace):
    with lab.sandbox() as gateway:
        root = gateway.root
        env = lab.environment(root)
        source, meta = root / "source", root / "seed.git"
        work = source / "work"
        for name, data in lab.fixture().items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        lab.git(env, work, "init", "-q", "--template=", "-b", "main", meta=meta)
        lab.git(env, work, "add", "-A", meta=meta)
        lab.git(env, work, "commit", "-qm", "Synthetic package fixture", meta=meta)
        lab.drift(env, root, "push", source, "-b", "shots", "--base", gateway.lab.main)
        for mode in modes:
            (meta / "index").unlink()
            yield from profile(gateway, env, meta, mode, trace)


if __name__ == "__main__":
    if sys.argv[1:2] == ["daemon"]:
        sys.exit(daemon(*sys.argv[2:4], sys.argv[4] == "1", sys.argv[5:]))
    parser = argparse.ArgumentParser(description=__doc__)
    options = ("live", "readonly", "uncached", "snapshot")
    parser.add_argument("--modes", choices=options, nargs="+", default=options)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--profile", action="store_true", help="trace FUSE and HTTP calls")
    args = parser.parse_args()
    for i in range(args.trials):
        for row in trial(args.modes[::-1] if i % 2 else args.modes, args.profile):
            print(json.dumps(dict(trial=i + 1, **row)), flush=True)
