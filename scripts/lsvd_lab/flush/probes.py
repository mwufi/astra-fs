"""One diagnostic process. No I/O from the probes until the writer closes."""

import argparse
import json
import os
import sys
from pathlib import Path
from time import monotonic_ns as clock

import instrument


def require(test, text):
    if not test:
        raise ValueError(text)


def hooks(engine):
    """Bracket the FUSE callbacks plus the layer RPC or the real librbd API."""
    events = {name: [] for name in ("write", "commit", "inner_w", "inner_c")}

    def wrap(obj, attr, label):
        original = getattr(obj, attr)

        def timed(*args, **kwargs):
            start = clock()
            value = original(*args, **kwargs)
            events[label].append([start, clock()])
            return value

        setattr(obj, attr, timed)

    if engine == "layer":
        from layer_client import Layer
        from layer_mount import Operations

        wrap(Layer, "write", "inner_w")
        wrap(Layer, "sync", "inner_c")
    else:
        from layer_driver import SyncDisk as Operations
        from volume import Volume

        setup = Volume.__init__

        def init(disk, *args, **kwargs):
            setup(disk, *args, **kwargs)
            wrap(disk.lib, "rbd_write", "inner_w")
            wrap(disk.lib, "rbd_flush", "inner_c")

        Volume.__init__ = init

    wrap(Operations, "write", "write")
    wrap(Operations, "fsync", "commit")
    return events


def breakdown(row, events, native):
    """Disjoint intervals in ns. Fail closed on skew, extra calls or mis-nesting."""
    start = row["start_ns"]
    out = {}
    for key, event, inner, segments in (
        ("ack_ns", "write", "inner_w", instrument.WRITE),
        ("flush_ns", "commit", "inner_c", instrument.SYNC),
    ):
        end = start + row[key]
        a, b = events[event]
        c, d = events[inner]
        require(start <= a <= c <= d <= b <= end, "outer measurement failed to bracket callback")
        out[event + "_dispatch"] = (a - start) + (end - b)
        out[event + "_adapter"] = (c - a) + (b - d)
        if native is None:
            out["rbd_write" if event == "write" else "rbd_flush"] = d - c
        else:
            stamps = [next(native) for _ in range(len(segments) + 1)]
            require(c <= stamps[0] <= stamps[-1] <= d and sorted(stamps) == stamps, "worker outside RPC")
            out[event + "_transport"] = (stamps[0] - c) + (d - stamps[-1])
            for segment, x, y in zip(segments, stamps[:-1], stamps[1:], strict=True):
                out[segment] = y - x
        start = end
    require(sum(out.values()) == row["ack_ns"] + row["flush_ns"], "incomplete attribution")
    return out


def attach(rows, log, native_log=None):
    events = json.loads(log.read_bytes())
    require(
        all(len(records) == len(rows) for records in events.values()), "duplicate or missing callbacks"
    )
    stamps = None
    if native_log:
        lines = native_log.read_text().splitlines()
        require(all(line.startswith("MARK ") for line in lines), "unexpected worker stderr")
        n = 2 + len(instrument.WRITE) + len(instrument.SYNC)
        require(len(lines) == len(rows) * n, "missing native marks")
        stamps = iter(int(line.split()[1]) for line in lines)
    for i, row in enumerate(rows):
        row["components"] = breakdown(row, {k: v[i] for k, v in events.items()}, stamps)


def serve(args):
    sys.path[:0] = [str(args.source / "scripts"), str(args.source)]
    import layer_driver

    events = hooks(args.engine)
    if args.engine == "layer":
        import layer_mount

        # The verifier and the uninstrumented mount always use the original release.
        original = layer_mount.main

        def main(argv):
            argv[argv.index("--bin") + 1] = str(args.source.parent / "profile/astra-layer")
            return original(argv)

        layer_mount.main = main
        with (args.home / "native").open("xb") as sink:
            os.dup2(sink.fileno(), 2)
    require(layer_driver.run(args) == 0, "unclean diagnostic writer")
    (args.home / "events.json").write_text(json.dumps(events))


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["serve"])
    cli.add_argument("engine", choices=["layer", "lsvd"])
    for arg in ("home", "source", "library"):
        cli.add_argument(arg, type=Path)
    serve(cli.parse_args())
