"""Compare fresh CLI processes on one local v1 object store.

A cold client has an empty DriftFS cache. The warm command reuses it, with
an empty destination. Do not interpret these figures as S3 or FUSE latency.
"""

import base64
import hashlib
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
BLOCK = 4096
STAMP = 1_700_000_000
SEED = 1228
N = 2048


def digest(data):
    return hashlib.sha256(data).hexdigest()


def elapsed(start):
    return round(1000 * (time.perf_counter() - start), 3)


def fixture(src, n):
    rng = random.Random(SEED)
    src.mkdir()
    includes, additions = [], []
    expected = 0
    for i in range(n):
        name = f"h{i:04d}.h"
        value = rng.randrange(1 << 30)
        expected = (expected + value) & 0xFFFFFFFF
        head = f"#define V{i:04d} {value}u\n// ".encode()
        filler = base64.b64encode(rng.randbytes(3072))
        (src / name).write_bytes(head + filler[: BLOCK - len(head) - 1] + b"\n")
        includes.append(f'#include "{name}"\n')
        additions.append(f"s+=V{i:04d};\n")
    main = (
        "#include <stdio.h>\n"
        + "".join(includes)
        + "int main(void){unsigned s=0;\n"
        + "".join(additions)
        + 'printf("%u\\n",s);return 0;}\n'
    )
    (src / "main.c").write_text(main)
    for path in src.iterdir():
        path.chmod(0o644)
        os.utime(path, (STAMP, STAMP))
    src.chmod(0o755)
    os.utime(src, (STAMP, STAMP))
    return str(expected)


def catalog(src):
    return {
        p.name: [digest(p.read_bytes()), p.stat().st_mode & 0o777, p.stat().st_mtime_ns]
        for p in sorted(src.iterdir())
    }


def build(src, compiler, expected):
    exe = src.parent / "program"
    start = time.perf_counter()
    subprocess.run([compiler, "-std=c11", "-O0", "main.c", "-o", str(exe)], cwd=src, check=True)
    compile_ms = elapsed(start)
    start = time.perf_counter()
    result = subprocess.check_output([str(exe)], cwd=src, text=True).strip()
    run_ms = elapsed(start)
    if result != expected:
        raise RuntimeError(f"incorrect program output {result!r}, expected {expected!r}")
    return {"compile_ms": compile_ms, "run_ms": run_ms, "output": result}


def main(binary):
    clients = {
        "blood": [str(Path(binary).resolve(strict=True))],
        "reference": [sys.executable, "-m", "driftfs"],
    }
    env = dict(os.environ, PYTHONPATH=str(HERE / "reference"))
    env.pop("DRIFT_CACHE", None)
    compiler = env.get("CC", "gcc")
    report = {
        "workload": "Local directory backend, same Blood snapshot, empty then reused application cache. No OS cache flush. Times include CLI startup and writing a new tree. Verification and build times are separate.",
        "platform": platform.system() + " " + platform.machine(),
        "python": platform.python_version(),
        "compiler": subprocess.check_output([compiler, "--version"], text=True).splitlines()[0],
        "headers": N,
        "seed": SEED,
        "header_bytes": BLOCK,
        "runs": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "src"
        expected = fixture(src, N)
        target = catalog(src)
        store = root / "store"

        def run(client, cache, *args):
            cmd = clients[client] + [
                "--store",
                str(store),
                "--cache",
                str(cache),
                "--stats",
                *map(str, args),
            ]
            start = time.perf_counter()
            p = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=120)
            ms = elapsed(start)
            if p.returncode:
                raise RuntimeError(p.stderr)
            return p.stdout.strip(), {"ms": ms, **json.loads(p.stderr)}

        snapshot, report["push"] = run("blood", root / "upload", "push", src)
        report["objects"] = {
            k: sum(f.is_file() for f in (store / k).rglob("*"))
            for k in ["packs", "pages", "commits", "refs"]
        }
        for trial in range(6):
            order = list(clients)
            if trial % 2:
                order.reverse()
            for client in order:
                cache = root / f"cache-{trial}-{client}"
                for phase in ["cold", "warm"]:
                    dst = root / f"checkout-{trial}-{client}-{phase}"
                    commit, stats = run(client, cache, "checkout", "main", dst)
                    if commit != snapshot or catalog(dst) != target:
                        raise RuntimeError("incorrect checkout")
                    built = build(dst, compiler, expected)
                    report["runs"].append(
                        {
                            "trial": trial + 1,
                            "client": client,
                            "cache": phase,
                            "checkout": stats,
                            "build": built,
                        }
                    )
        report["median_checkout_ms"] = {
            client: {
                phase: round(
                    statistics.median(
                        r["checkout"]["ms"]
                        for r in report["runs"]
                        if r["client"] == client and r["cache"] == phase
                    ),
                    3,
                )
                for phase in ["cold", "warm"]
            }
            for client in clients
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 scripts/build_fixture.py ./drift")
    main(sys.argv[1])
