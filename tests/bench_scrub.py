#!/usr/bin/env python3
"""Replay a synthetic 2 GiB editing timeline through Swift pages and a native v1 gateway."""

import argparse
import base64
import contextlib
import hashlib
import io
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "mac/Local")]

import r2_native
from bridges.cloud.http import Gateway
from bridges.cloud.origin import Origin
from bridges.cloud.staging import Staging
from reference.driftfs.layout import FRAME, Packer, key
from reference.driftfs.repo import Repo
from reference.driftfs.store import LocalStore, S3Store
from scripts import astra, astra_auth

SIZE, CHUNK, PATH = 2 << 30, 16 << 20, "timeline.mov"
LATE = 111 * CHUNK
PLAYING = ("play", "pressure")

# Link the actual player LRU and planner. Only the history supplied to missing()
# differs. Each miss waits for verified v1 bytes before continuing this sample.
DRIVER = r"""
import Foundation

var pages = VideoPages(size: Int64(CommandLine.arguments[2])!)
var ahead = VideoReadAhead(adaptiveScrub: CommandLine.arguments[1] == "adaptive")
var usage = rusage()
func reply(_ line: String) {
    FileHandle.standardOutput.write(Data((line + "\n").utf8))
}
reply("ready")
while let line = readLine() {
    let arg = line.split(separator: " ").map { Int64($0)! }
    let sample = arg[0]..<(arg[0] + arg[1])
    if arg[2] == 1 {
        if arg.count == 4 {
            ahead.update(duration: 128, position: Double(arg[0]) / Double(16 << 20),
                         playing: arg[3] == 1, size: Int64(CommandLine.arguments[2])!, now: 0)
        }
        ahead.seek()
    }
    _ = ahead.observe(sample)
    var result = Data()
    while result.count < sample.count {
        let remaining = (sample.lowerBound + Int64(result.count))..<sample.upperBound
        if let bytes = pages.cached(remaining) {
            result.append(bytes)
            continue
        }
        if CommandLine.arguments[1] == "demand" { ahead.seek() }
        let fetch = pages.missing(remaining, ahead: &ahead)
        reply("read \(fetch.lowerBound) \(fetch.count)")
        var body = Data(count: fetch.count)
        let n = body.withUnsafeMutableBytes { fread($0.baseAddress, 1, $0.count, stdin) }
        guard n == fetch.count else { exit(2) }
        pages.insert(fetch, body: body)
        ahead.completed(fetch)
    }
    precondition(getrusage(RUSAGE_SELF, &usage) == 0)
    reply("done \(pages.byteCount) \(usage.ru_maxrss)")
    FileHandle.standardOutput.write(result)
}
"""


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def source(start, length):
    # Independently addressable, distinct frames. No 2 GiB file or generator state.
    first, skip = divmod(start, FRAME)
    frames = range(first, (start + length + FRAME - 1) // FRAME)
    data = b"".join(hashlib.shake_128(i.to_bytes(8, "big")).digest(FRAME) for i in frames)
    return data[skip:skip + length]


def fixture():
    packer = Packer({}, lambda *_: None)
    chunks = [packer.add(source(i, CHUNK)) for i in range(0, SIZE, CHUNK)]
    packs = {key("packs", loc[2]): i * CHUNK for i, loc in enumerate(chunks)}
    require(len(packs) == SIZE // CHUNK, "fixture deduplicated")
    return packs, {
        "": dict(kind="dir", mode=0o755, mtime=1),
        PATH: dict(kind="file", mode=0o640, mtime=1, size=SIZE, chunks=chunks),
    }


class Synthetic(S3Store):
    """Use the Mac socket relay with generated source packs and local edit objects."""

    def __init__(self, root, packs, delay):
        super().__init__("scrub", "fixture", client=object())
        self.local = LocalStore(root)
        self.cas, self.read_ref = self.local.cas, self.local.read_ref
        self.packs, self.delay = packs, delay
        self.stats = Counter()

    def __str__(self):
        return f"s3://{self.bucket}/{self.prefix}"

    def get(self, name, offset=0, length=None):
        if name in self.packs:
            require(length is not None and offset + length <= CHUNK, "whole/outside source pack")
            data = source(self.packs[name] + offset, length)
        else:
            data = self.local.get(name, offset, length)
        if name.startswith("packs/"):
            if self.delay:
                time.sleep(self.delay / 1000)
            self.stats.update(pack_gets=1, pack_bytes=len(data))
        else:
            self.stats.update(metadata_get_bytes=len(data))
        return data

    def put(self, name, data):
        self.local.put(name, data)
        if name.startswith("packs/"):
            self.stats.update(pack_puts=1, pack_write_bytes=len(data))
        else:
            self.stats.update(metadata_write_bytes=len(data))


@contextlib.contextmanager
def gateway(root, store, binary):
    with contextlib.ExitStack() as stack:
        stack.enter_context(r2_native.transport(store))
        origin = stack.enter_context(contextlib.closing(Origin(store, binary)))
        stage = stack.enter_context(contextlib.closing(Staging(root / "state", origin, "scrub")))
        server = stack.enter_context(Gateway(("127.0.0.1", 0), origin, stage, root / "auth.json"))
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        client = astra.Gateway(f"http://127.0.0.1:{server.server_port}", root / "tokens/agent.token")
        client.read_attempts = 1
        yield stack.enter_context(contextlib.closing(client))


def trace():
    # 16 MiB/s proxy. Triples are (offset, size, explicit seek).
    cold = [(LATE + 37, 6 * FRAME, True)]
    yield "cold_seek", cold
    yield "repeat_scrub", [
        (LATE + i * FRAME + 37, FRAME // 2, True) for i in [0, 1, 3, 5, 2, 0] * 2
    ]
    yield "play", [(9 * CHUNK + i * FRAME // 2, FRAME // 2, i == 0) for i in range(256)]
    jumps = (107, 4, 65, 21, 89, 44, 125, 15, 81, 99, 2, 109)
    yield "jumps", [
        (second * CHUNK + i * FRAME + 173, 48 << 10, i == 0)
        for second, count in zip(jumps, [1, 2, 3, 4, 6, 8] * 2)
        for i in range(count)
    ]
    # Leave as soon as the fourth adjacent miss has triggered speculation.
    yield "cut_at_four", [
        (second * CHUNK + i * FRAME + 173, 48 << 10, i == 0)
        for second in (91, 23, 79, 13, 106, 62, 3, 98, 46, 11, 108, 16)
        for i in range(4)
    ]
    yield "sparse", [(i, 4096, True) for i in (0, SIZE - 4096, SIZE // 2 - 13, SIZE // 4)]
    yield "pressure", [(50 * CHUNK + i * (1 << 20), 1 << 20, i == 0) for i in range(65)]
    yield "revisit", cold


def read(api, pin, start, size):
    buf = io.BytesIO()
    api.read(pin, PATH, buf, SIZE, start, size)
    return buf.getvalue()


def replay(api, pin, store, driver, policy, observe):
    results = {}
    peak, rss = 0, 0
    with subprocess.Popen([driver, policy, str(SIZE)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as swift:
        require(swift.stdout.readline() == b"ready\n", "Swift driver failed to start")
        for name, samples in trace():
            # Supply identical playback observations to both arms only in the opt-in run.
            state = f" {int(name in PLAYING)}" if observe else ""
            before = store.stats.copy()
            times = []
            calls = transferred = hits = useful = 0
            for start, length, seek in samples:
                useful += length
                previous = calls
                t = time.perf_counter_ns()
                swift.stdin.write(f"{start} {length} {int(seek)}{state}\n".encode())
                swift.stdin.flush()
                while True:
                    action, a, b = swift.stdout.readline().split()
                    if action == b"done":
                        peak, rss = max(peak, int(a)), max(rss, int(b))
                        actual = swift.stdout.read(length)
                        break
                    require(action == b"read" and 0 < int(b) <= 8 * FRAME, "unbounded fetch")
                    calls += 1
                    transferred += int(b)
                    swift.stdin.write(read(api, pin, int(a), int(b)))
                    swift.stdin.flush()
                times.append((time.perf_counter_ns() - t) / 1e6)
                hits += previous == calls
                require(actual == source(start, length), f"{policy} {name} wrong bytes at {start}")
            delta = store.stats - before
            results[name] = dict(
                samples=len(times), sample_bytes=useful, local_hits=hits,
                ranges=calls, range_bytes=transferred, range_amp=round(transferred / useful, 3),
                pack_gets=delta["pack_gets"], pack_bytes=delta["pack_bytes"],
                pack_amp=round(delta["pack_bytes"] / useful, 3),
                metadata_get_bytes=delta["metadata_get_bytes"],
                elapsed_ms=sum(times), p95_ms=sorted(times)[math.ceil(.95 * len(times)) - 1],
            )
        swift.stdin.close()
        require(swift.wait() == 0, "Swift driver failed")
    meter = api.json("meter")
    require(meter["whole_files"] == 0, "unexpected whole file")
    for client, server in (("ranges", "ranges"), ("range_bytes", "file_bytes")):
        require(sum(r[client] for r in results.values()) == meter[server], "v1 meter mismatch")
    require(results["cold_seek"]["pack_gets"] and results["revisit"]["pack_gets"], "expected eviction")
    require(results["sparse"]["pack_bytes"] == 5 * FRAME, "sparse range amplified")
    warm = results["repeat_scrub"]
    require(not warm["ranges"] and not warm["pack_gets"], "repeated scrub missed")
    require(peak == 64 << 20, "cache did not saturate at budget")
    return dict(phases=results, cache_peak_bytes=peak, swift_peak_rss_bytes=rss)


def edits(root, store, binary, base):
    pins = [base]
    window = LATE + FRAME - 4096
    versions = [source(window - 32, 8192 + 64)]
    with gateway(root, store, binary) as api:
        before = store.stats.copy()
        for relative, data in ((0, b"A" * 8192), (2048, b"B" * 4096)):
            part = dict(offset=window + relative, data=base64.b64encode(data).decode())
            spec = dict(branch="main", base=pins[-1], path=PATH, message="cut", size=SIZE,
                        keep=SIZE, parts=[part])
            pins.append(api.json("patch", spec, repeat=False)["commit"])
            old = versions[-1]
            i = 32 + relative
            versions.append(old[:i] + data + old[i + len(data):])
        delta = store.stats - before
        meter = api.json("meter")
        for field, label in (("pack_gets", "pack_gets"), ("pack_bytes", "read_bytes"),
                             ("pack_puts", "pack_puts"), ("pack_write_bytes", "write_bytes")):
            require(delta[field] == meter["patch_" + label], f"wrong patch {field}")
        # The first edit carves two frames. The second revisits only the carved bytes.
        require(delta["pack_bytes"] == 2 * FRAME + 8192, "edit read amplification")
        require(delta["pack_write_bytes"] == meter["patch_bytes"] == 12288, "edit write amplification")
        try:
            api.json("patch", spec, repeat=False)
        except astra.Conflict:
            pass
        else:
            raise AssertionError("stale patch accepted")
    with gateway(root, store, binary) as api:
        require(api.head("main") == pins[-1], "changed head")
        for pin, expected in zip(pins, versions):
            require(read(api, pin, window - 32, len(expected)) == expected, "pin changed")
    return dict(delta, patch_bytes=meter["patch_bytes"], pins_verified=len(pins), stale_rejected=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=os.environ.get("DRIFT_BIN", ROOT / "drift"))
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--delay-ms", type=int, default=4, help="synthetic delay per pack GET")
    parser.add_argument("--adaptive", action="store_true",
                        help="compare standard read-ahead with --astra-adaptive-scrub on paused seeks")
    args = parser.parse_args()
    if platform.system() != "Darwin" or args.rounds < 1 or args.delay_ms < 0:
        parser.error("requires macOS, positive rounds and nonnegative delay")
    binary = args.binary.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        driver = root / "player"
        (root / "main.swift").write_text(DRIVER)
        subprocess.run(["/usr/bin/swiftc", "-O", "-module-cache-path", root / "modules",
                        ROOT / "mac/Playback/Sources/VideoRanges.swift", root / "main.swift",
                        "-o", driver], check=True)
        with contextlib.redirect_stdout(io.StringIO()):
            status = astra_auth.main(["init", "--auth-file", str(root / "auth.json"),
                                      "--output-dir", str(root / "tokens")])
            require(status == 0, "local auth setup failed")
        packs, rows = fixture()
        store = Synthetic(root / "objects", packs, args.delay_ms)
        base = Repo(store)._finish("main", None, None, rows, "fixture").id
        runs = {"ahead": [], "adaptive": []} if args.adaptive else {"demand": [], "ahead": []}
        for i in range(args.rounds):
            for policy in (reversed(runs) if i % 2 else runs):
                with gateway(root, store, binary) as api:
                    runs[policy].append(replay(api, base, store, driver, policy, args.adaptive))
        report = dict(size_bytes=SIZE, rounds=args.rounds, pack_get_delay_ms=args.delay_ms,
                      trace_sha256=hashlib.sha256(json.dumps(list(trace())).encode()).hexdigest(),
                      arch=platform.machine(), macos=platform.mac_ver()[0],
                      edits=edits(root, store, binary, base))
        if args.adaptive:
            report["playing_phases"] = PLAYING
        for policy, trials in runs.items():
            summary = trials[0]
            summary["swift_peak_rss_bytes"] = max(t["swift_peak_rss_bytes"] for t in trials)
            for name, phase in summary["phases"].items():
                for field in phase:
                    values = [trial["phases"][name][field] for trial in trials]
                    if field.endswith("_ms"):
                        phase[field] = round(statistics.median(values), 3)
                    else:
                        require(len(set(values)) == 1, f"unstable {policy} {name} {field}")
            report[policy] = summary
        if args.adaptive:
            for name, previous in report["ahead"]["phases"].items():
                current = report["adaptive"]["phases"][name]
                for field in ("ranges", "range_bytes", "pack_gets", "pack_bytes"):
                    require(current[field] <= previous[field], f"adaptive {name} increased {field}")
                if name in ("jumps", "cut_at_four"):
                    require(current["pack_bytes"] < previous["pack_bytes"], f"no savings on {name}")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
