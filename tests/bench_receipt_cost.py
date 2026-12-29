"""Profile an HTTP /head and receipted /patch through the desktop socket and Moto.

Use --lab and --interleave to rotate the CLI, a fresh worker and one persistent
worker on the same branch. --prepare-lab writes a temporary Blood entry point
in a separate source copy. No gateway or engine files are changed.
"""

import argparse
import base64
import contextlib
import itertools
import json
import os
import random
import sys
import tempfile
import threading
from pathlib import Path
from time import perf_counter_ns as clock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_patch_worker as worker
from bench_patch_s3 import BLOCK, IMAGE, STORE, astra, check, emulator, gateway, seed, verify
from bridges.cloud.origin import Error, Native, Origin
from reference.driftfs.cache import digest
from reference.driftfs.store import Conflict, S3Store
from store import s3_bridge

SLOT_WAIT = 2
REPLY_TIMEOUT = 4


def prepare_lab(dest):
    """Adapt only a disposable copy of the framed lab worker for this socket."""
    root = Path(__file__).resolve().parents[1]
    check(dest.resolve().parent != root and (dest.parent / "package.blood").is_file(),
          "choose a new directory in a separate temporary source copy")
    src = (root / "labs/patch_worker.blood").read_text()
    start = src.index('    let dir = std.sys.Fs.lstat("store")')
    end = src.index("    let client = drift.store.connect(root)?", start)
    src = src[:start] + f'''    if (cwd.mode.to_u64() & 63) != 0 ||
       (std.sys.Env.var("ASTRA_R2_SOCKET") ?? "").is_empty() {{ return 2 }}
    let root = "{STORE}"
''' + src[end:]
    for old, new in (
        ("namespace drift.worker", "namespace drift.receipt"),
        ('s.patch_file("main", base, "image", "manifest", "snapshot")',
         'drift.lab_patch(mut s, base)'),
    ):
        check(old in src, "unexpected worker template")
        src = src.replace(old, new)
    dest.mkdir(mode=0o700)
    (dest / "worker.blood").write_text(src)
    (dest / "adapter.blood").write_text("""namespace drift
pub fn lab_patch(mut s: Session, base: str) -> str
    needs {std.sys.Fs, std.sys.Process, std.sys.Clock, std.sys.Random, std.sys.Stdio, std.os.Libc}
    fails {std.sys.IoError, format.Invalid, store.Problem} {
    patch_report(mut s, "main", base, "image", "manifest", "snapshot", true)?
}
""")


@contextlib.contextmanager
def _manifest(lock, source, target):
    # The gateway admits at most two PATCHes. Bound the second writer's
    # wait before any handoff, separate from the worker reply deadline.
    if not lock.acquire(timeout=SLOT_WAIT):
        raise Error(503, "patch worker busy", **{"Retry-After": "1"})
    try:
        os.link(source, target)
        try:
            yield
        finally:
            target.unlink()
    finally:
        lock.release()


@contextlib.contextmanager
def lab(home, args, modes):
    """One request owns the manifest and child stream through reply or retirement."""
    slot = home / "worker"
    slot.mkdir(mode=0o700)
    manifest = slot / "manifest"
    command = [str(args.lab), "--private-lab"]
    socket = os.environ["ASTRA_R2_SOCKET"]
    lock = threading.Lock()
    live = None
    # The final stale request checks the existing worker after other CLI commits.
    dispatch = iter((*modes, "fresh" if args.fresh else "live"))
    cli = Native.run
    with (patch.dict(worker.ENV, {"ASTRA_R2_SOCKET": socket}, clear=True),
          patch.object(worker, "TIMEOUT", REPLY_TIMEOUT), contextlib.ExitStack() as session):

        def exchange(mode, frame):
            nonlocal live
            try:
                with contextlib.ExitStack() as once:
                    if mode == "fresh":
                        child = once.enter_context(worker.child(slot, command))
                    else:
                        if live is None:
                            live = session.enter_context(worker.child(slot, command))
                        child = live
                    return worker.exchange(child, frame)
            except (OSError, RuntimeError):
                if mode == "live":
                    live = None
                    # Unwind the child with the failure so it is killed and
                    # reaped before unlinking. Never replay a possible CAS.
                    session.__exit__(*sys.exc_info())
                raise Error(502, "patch outcome uncertain. Check branch history before retrying") from None

        def run(engine, *argv, receipt=False):
            check(engine.store == STORE, "unexpected worker store")
            # The prototype only understands this fixed v1 fixture. Choose the
            # ordinary CLI before handing off any bytes, never on worker error.
            if not receipt or len(argv) != 10 or argv[:-1] != (
                "patch", "--base", argv[2], "-b", "main", "-m", "snapshot", "--", "image"
            ):
                return cli(engine, *argv, receipt=receipt)
            with open(argv[-1], "rb") as src:
                if src.read(8) != b"PATCH/1\n":
                    return cli(engine, *argv, receipt=receipt)
            mode = next(dispatch)
            if mode == "cli":
                return cli(engine, *argv, receipt=receipt)
            with _manifest(lock, argv[-1], manifest):
                result = exchange(mode, worker.patch(argv[2].encode("ascii")))
            if result == b"CONFLICT":
                raise Conflict()
            check(result != b"INVALID", "worker rejected manifest")
            return result

        with patch.object(Native, "run", run):
            yield


@contextlib.contextmanager
def profile():
    spans, connections = [], []
    serve = s3_bridge.serve_existing

    def connected(*args, **kwargs):
        connections.append(1)
        return serve(*args, **kwargs)

    def record(cls, name, storage=False):
        fn = getattr(cls, name)

        def timed(obj, *args, **kwargs):
            key = name + "_" + args[0].split("/")[0] if storage else name
            start = clock()
            result = fn(obj, *args, **kwargs)
            spans.append((key, start, clock()))
            return result

        return patch.object(cls, name, timed)

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(s3_bridge, "serve_existing", connected))
        for method in ("get", "read_ref", "put", "cas"):
            stack.enter_context(record(S3Store, method, True))
        for cls, method in ((Native, "run"), (Origin, "patch"), (Origin, "patch_receipt")):
            stack.enter_context(record(cls, method))
        yield spans, connections


def breakdown(head_ns, post_ns, head, post):
    # S3 calls are sequential here. Partition elapsed time at the SDK boundaries
    # rather than adding inclusive Native.run and Origin.patch timings together.
    check([s[0] for s in head] == ["read_ref_refs", "get_commits"], "unexpected head trace")
    calls = post[:-3]
    check([s[0] for s in calls] == [
        "get_refs", "get_commits", "get_pages", "get_packs", "put_packs", "put_pages",
        "put_commits", "read_ref_refs", "cas_refs",
    ], "unexpected patch trace")
    check([s[0] for s in post[-3:]] == ["run", "patch", "patch_receipt"], "wrong receipt path")
    check(all(a[2] <= b[1] for a, b in zip(calls, calls[1:])), "overlapping SDK calls")
    sdk = {name: end - start for name, start, end in calls}
    (_, start, end), (_, a, b), (_, c, d) = post[-3:]
    phases = dict(head_sdk=sum(y - x for _, x, y in head),
                  post_sdk=sum(sdk.values()), launch=calls[0][1] - start,
                  native_gaps=calls[-1][2] - calls[0][1] - sum(sdk.values()),
                  return_path=end - calls[-1][2], gateway_patch=b - a - (end - start),
                  receipt=d - c, post_other=post_ns - (b - a) - (d - c))
    phases["head_other"] = head_ns - phases["head_sdk"]
    check(min(phases.values()) >= 0 and sum(phases.values()) == head_ns + post_ns, "bad timing")
    return dict(total=head_ns + post_ns, head=head_ns, post=post_ns, **phases, **sdk,
                head_ref=head[0][2] - head[0][1], head_commit=head[1][2] - head[1][1])


def measure(home, args, meter):
    pin, image = seed(STORE, 1)
    original = digest(image)
    # Each full block of 18 timed writes uses all six orders exactly once.
    if args.interleave:
        order = ("cli", "fresh", "live")
        block = tuple(itertools.chain.from_iterable(itertools.permutations(order)))
        modes = order + block * ((args.writes - 3) // len(block))
    else:
        mode = ("fresh" if args.fresh else "live") if args.lab else "cli"
        modes = (mode,) * args.writes
    samples = {mode: [] for mode in modes}
    records = []
    rng = random.Random(42)
    headers = {"X-Astra-Patch-Receipt": "1"}
    with gateway(home, args) as api:
        driver = lab(home, args, modes) if args.lab else contextlib.nullcontext()
        with driver, profile() as (spans, connections):
            meter.take()
            for i, mode in enumerate(modes):
                offset = i * (IMAGE // BLOCK) // args.writes * BLOCK
                data = rng.randbytes(BLOCK)
                part = dict(offset=offset, data=base64.b64encode(data).decode())
                request = dict(branch="main", base=pin, path="image", message="snapshot",
                               keep=IMAGE, size=IMAGE, parts=[part])
                spans.clear()
                start = clock()
                tip = api.head("main")
                head_ns = clock() - start
                check(tip == pin, "unexpected head")
                split = len(spans)
                start = clock()
                reply = api.json("patch", request, repeat=False, headers=headers)
                post_ns = clock() - start
                samples[mode].append(breakdown(head_ns, post_ns, spans[:split], spans[split:]))
                calls = meter.take()
                check(len(calls) == 11 and all(e.status in (200, 206) for e in calls)
                      and sum(e.method == "GET" for e in calls) == 7
                      and sum(e.method == "PUT" for e in calls) == 4
                      and calls[-1].key == "refs/main" and calls[-1].match not in ("*", "", None),
                      "expected seven GETs and four PUTs ending with If-Match")
                check(reply.keys() == {"receipt", "commit"}, "missing receipt")
                records.append((request, reply))
                image[offset:offset + BLOCK] = data
                pin = astra.commit(reply["commit"])
            socket_count = len(connections)
            check(socket_count == modes.count("cli") + modes.count("fresh") + int("live" in modes),
                  "unexpected number of native socket connections")
            try:
                api.json("patch", records[0][0], repeat=False, headers=headers)
            except astra.Conflict:
                stale = meter.take()
                check(stale and all(e.method == "GET" for e in stale), "stale write mutated store")
            else:
                raise AssertionError("stale base accepted")
            stop = clock()
        close_ns = clock() - stop
        stats = api.json("meter")
        check(stats["patches"] == args.writes and stats["patch_bytes"] == args.writes * BLOCK
              and stats["patch_read_bytes"] == args.writes * (128 << 10)
              and stats["patch_write_bytes"] == args.writes * BLOCK, "unexpected patch traffic")
    verify(image, original, records)
    return dict(writes=args.writes, image_bytes=IMAGE, write_bytes=BLOCK, sockets=socket_count,
                gets_per_write=7, puts_per_write=4,
                teardown_ms=round(close_ns / 1e6, 4),
                modes={k: summarize(rows, samples.get("cli")) for k, rows in samples.items()})


def summarize(samples, cli):
    warm = samples[1:]
    summary = {}
    for k in warm[0]:
        times = sorted(row[k] / 1e6 for row in warm)
        stats = {"mean": sum(times) / len(times)}
        for p in (50, 95):
            stats[f"p{p}"] = times[(p * len(times) - 1) // 100]
        summary[k] = {label: round(value, 4) for label, value in stats.items()}
    result = dict(first_ms=round(samples[0]["total"] / 1e6, 4), warm=len(warm), ms=summary)
    if cli is not None and samples is not cli:
        result["faster_than_cli"] = sum(a["total"] < b["total"] for a, b in zip(warm, cli[1:]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-lab", type=Path, help="generate a worker in a scratch copy")
    parser.add_argument("--bin", type=Path, default=Path("./drift"))
    parser.add_argument("--lab", type=Path, help="opt in to a lab worker built with --prepare-lab")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--interleave", action="store_true", help="rotate all six orders after warmup")
    modes.add_argument("--fresh", action="store_true", help="start the lab worker per write")
    parser.add_argument("--writes", type=int, default=21)
    args = parser.parse_args()
    if args.prepare_lab:
        prepare_lab(args.prepare_lab)
        return
    if args.interleave and (not args.lab or args.writes < 21 or (args.writes - 3) % 18):
        parser.error("--interleave requires --lab and 3 warmup writes plus full blocks of 18")
    if not 2 <= args.writes <= 128 or args.fresh and not args.lab:
        parser.error("use 2..128 writes and supply --lab with --fresh")
    if args.lab:
        args.lab = args.lab.resolve(strict=True)
    args.worker = False  # bench_patch_s3.gateway always uses the desktop socket here.
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
        os.environ.update(PATH=os.defpath, HOME=tmp, TMPDIR=tmp, LANG="C.UTF-8",
                          NO_PROXY="127.0.0.1", AWS_ACCESS_KEY_ID="testing",
                          AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="us-east-1",
                          AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                          AWS_SHARED_CREDENTIALS_FILE=os.devnull)
        with emulator() as (meter, _, versions):
            result = measure(Path(tmp), args, meter)
            print(json.dumps({**versions, **result}, sort_keys=True))


if __name__ == "__main__":
    main()
