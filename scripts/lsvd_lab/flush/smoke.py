"""Local direct-callback smoke only. Never mounts or uses cloud services."""

import json
import os
import sys
import tempfile
from pathlib import Path
from statistics import median
from time import monotonic_ns as clock

from probes import attach, hooks, require
from layer_workload import singles, initial


def run(where):
    root = where / "baseline"
    sys.path.insert(0, str(root / "scripts"))
    import layer_mount
    from layer_client import Layer

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        homes = [folder / "baseline", folder / "profile"]
        original = initial()
        for home in homes:
            (home / "base").mkdir(parents=True)
        (homes[0] / "base/1").write_bytes(original)
        os.link(homes[0] / "base/1", homes[1] / "base/1")
        for mode, home in enumerate(homes):
            expected = bytearray(original)
            if mode:
                events = hooks("layer")
            program = where / "profile/astra-layer" if mode else root / "labs/layer/astra-layer"
            # Only the test child inherits the diagnostic fd.
            with (home / "markers").open("xb") as diagnostics:
                saved = os.dup(2)
                try:
                    os.dup2(diagnostics.fileno(), 2)
                    process = Layer(program, home)
                finally:
                    os.dup2(saved, 2)
                    os.close(saved)
            rows = []
            with process:
                ops = layer_mount.Operations(process, layer_mount.register(home))
                fh = ops.open("/volume", os.O_RDWR)
                for offset, body in singles():
                    start = clock()
                    n = ops.write(None, body, offset, fh)
                    accepted = clock()
                    status = ops.fsync(None, 0, fh)
                    end = clock()
                    require(n == len(body) and status == 0, "short write or sync")
                    require(process.read(1, offset, n) == body, "stale read")
                    expected[offset : offset + n] = body
                    rows.append(
                        dict(
                            block_bytes=n,
                            start_ns=start,
                            ack_ns=accepted - start,
                            flush_ns=end - accepted,
                        )
                    )
            with Layer(root / "labs/layer/astra-layer", home, readonly=True) as reader:
                for offset in range(0, len(original), 1 << 20):
                    require(
                        reader.read(1, offset, 1 << 20) == expected[offset : offset + (1 << 20)], "replay"
                    )
            if mode:
                (home / "events").write_text(json.dumps(events))
                attach(rows, home / "events", home / "markers")
            for width in (4096, 16384):
                cohort = [r for r in rows if r["block_bytes"] == width]
                print(
                    home.name,
                    width,
                    len(cohort),
                    "median microseconds",
                    median(r["ack_ns"] + r["flush_ns"] for r in cohort) / 1e3,
                )
                if mode:
                    for key in cohort[0]["components"]:
                        print(key, round(median(r["components"][key] for r in cohort) / 1e3, 3))
        require(
            (homes[0] / "layer.wal").read_bytes() == (homes[1] / "layer.wal").read_bytes(),
            "different logs",
        )
        print("Identical WALs and both 64 MiB images verified by the uninstrumented reader")


if __name__ == "__main__":
    run(Path(__file__).resolve().parent.parent)
