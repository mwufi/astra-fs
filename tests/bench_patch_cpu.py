"""Measure durable Blood CLI publications for aligned 4 KiB writes on a 64 MiB image."""

import argparse
import hashlib
import json
import os
import random
import resource
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

SIZE = 64 << 20
BLOCK = 4096


def workload(trace):
    if trace == "random":
        rng = random.Random(312)
        edits = [(rng.randrange(SIZE // BLOCK) * BLOCK, rng.randbytes(BLOCK)) for _ in range(128)]
        return random.Random(137).randbytes(SIZE), [[edit] for edit in edits]

    # Share exactly the lab's image, offsets, replacement bytes and seed.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.lsvd_lab import workload as lab

    edits = next(ops for name, _, ops in lab.writes(lab.SEED) if name == "spread_4096")
    if trace == "lsvd-sync":
        return lab.initial(), [[edit] for edit in edits[:32]]
    # PATCH/1 requires sorted disjoint ranges. These writes touch distinct pages.
    return lab.initial(), [sorted(edits)]


def cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime, usage.ru_stime


class Trial:
    def __init__(self, work, binary, source, env):
        work.mkdir()
        self.work = work
        self.binary = binary
        self.env = env
        self.store = work / "store"
        self.samples = []
        self.base = self.head = self.call("push", source).stdout.decode().strip()
        self.pins = [self.base]

    def call(self, *args):
        return subprocess.run(
            [self.binary, "--store", self.store, "--stats", *args],
            capture_output=True, check=True, env=self.env, timeout=90,
        )

    def write(self, manifest):
        user, system = cpu()
        start = time.perf_counter_ns()
        result = self.call("patch", "--base", self.head, "--", "image", manifest)
        elapsed = time.perf_counter_ns() - start
        after_user, after_system = cpu()
        report = json.loads(result.stdout)
        stats = json.loads(result.stderr)
        self.head = report["commit"]
        self.pins.append(self.head)
        self.samples.append(dict(
            wall_ms=elapsed / 1e6, user_ms=(after_user - user) * 1000,
            system_ms=(after_system - system) * 1000,
            pack_read=report["patch_read_bytes"], pack_write=report["patch_write_bytes"],
            meta_read=stats["get_bytes"] - report["patch_read_bytes"],
            meta_write=stats["put_bytes"] - report["patch_write_bytes"],
        ))

    def object_bytes(self, kind, digest):
        data = (self.store / kind / digest[:2] / digest).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"corrupt {kind} object")
        return data

    def check_packs(self):
        # Walk the published pins after timing. Check every pack against its
        # stored name, and count when the chunk spans all bytes in a new pack.
        seen = set()
        single_packs = single_bytes = 0
        for index, pin in enumerate(self.pins):
            commit = self.object_bytes("commits", pin)
            descriptor = json.loads(commit)
            if index and descriptor["parents"] != [self.pins[index - 1]]:
                raise ValueError("broken commit chain")
            page = self.object_bytes("pages", descriptor["pages"][0][1])
            raw = zlib.decompress(page)
            chunks = json.loads(raw)[1][1]["chunks"]
            for chunk, size, pack, offset, total, _ in chunks:
                if pack in seen:
                    continue
                seen.add(pack)
                if len(self.object_bytes("packs", pack)) != total:
                    raise ValueError("wrong pack length")
                if index and offset == 0 and size == total:
                    if chunk != pack:
                        raise ValueError("wrong digest for single-item pack")
                    single_packs += 1
                    single_bytes += size
        return commit, page, len(raw), len(chunks), single_packs, single_bytes

    def finish(self, image, expected, save_fixture, trial):
        if self.call("head", "main").stdout.decode().strip() != self.head:
            raise ValueError("branch head mismatch")
        for pin, data in ((self.base, image), (self.head, expected)):
            self.call("verify", pin)
            if self.call("cat", pin, "image").stdout != data:
                raise ValueError(f"content mismatch for {pin}")
        commit, page, raw_size, locators, singles, single_bytes = self.check_packs()
        out = dict(binary=str(self.binary), trial=trial, publications=len(self.samples), page_bytes=len(page),
                   json_bytes=raw_size, locators=locators, single_packs=singles, single_bytes=single_bytes,
                   digest=hashlib.sha256(expected).hexdigest())
        for key in self.samples[0]:
            out[key] = round(statistics.mean(s[key] for s in self.samples), 4)
        wall = sorted(s["wall_ms"] for s in self.samples)
        out["p50_ms"] = round(statistics.median(wall), 4)
        out["p95_ms"] = round(wall[(len(wall) * 95 - 1) // 100], 4)
        if save_fixture:
            (self.work / "commit").write_bytes(commit)
            (self.work / "page").write_bytes(page)
            (self.work / "frame").write_bytes(expected[:131072])
        return out


def profile_kernels(work, profiles, reports, env):
    # Use the same bytes for both profilers, including timestamp and nonce.
    samples = [[] for _ in profiles]
    indices = range(len(profiles))
    for trial in range(9):
        for i in indices if trial % 2 == 0 else reversed(indices):
            result = subprocess.run([profiles[i]], cwd=work, env=env, stdout=subprocess.PIPE,
                                    timeout=60, check=True)
            samples[i].append(json.loads(result.stdout))
    for report, values in zip(reports, samples):
        report["profile_ns"] = {k: statistics.median(row[k] for row in values) for k in values[0]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", nargs="+", type=Path)
    parser.add_argument("--profile", nargs="+", type=Path, help="matching drift.bench.main binaries")
    parser.add_argument("--trace", choices=("random", "lsvd-sync", "lsvd-batch"), default="random")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("expected positive rounds")
    if args.profile and len(args.profile) != len(args.binary):
        parser.error("supply one profiler per CLI binary")
    profiles = [p.resolve(strict=True) for p in args.profile or []]
    env = {k: v for k, v in os.environ.items() if not k.startswith("DRIFT_")}
    image, batches = workload(args.trace)
    for trial in range(args.rounds):
        with tempfile.TemporaryDirectory(prefix="patch-cpu-") as directory:
            root = Path(directory).resolve()
            source = root / "input"
            source.mkdir()
            (source / "image").write_bytes(image)
            runs = [Trial(root / str(i), binary.resolve(strict=True), source, env)
                    for i, binary in enumerate(args.binary)]
            expected = bytearray(image)
            manifest = root / "manifest"
            for i, edits in enumerate(batches):
                body = bytearray(b"PATCH/1\n" + struct.pack("<3Q", SIZE, SIZE, len(edits)))
                for pos, block in edits:
                    expected[pos:pos + BLOCK] = block
                    body += struct.pack("<2Q", pos, len(block)) + block
                manifest.write_bytes(body)
                for run in runs if (i + trial) % 2 == 0 else reversed(runs):
                    run.write(manifest)
            reports = [run.finish(image, expected, bool(profiles) and i == 0, trial + 1)
                       for i, run in enumerate(runs)]
            if profiles:
                profile_kernels(runs[0].work, profiles, reports, env)
            for report in reports:
                report.update(trace=args.trace, writes=sum(map(len, batches)))
                print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
