"""Measure the same pinned movie with AVAssetImageGenerator and the Mac app's player."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[2]


def check(ok, why):
    if not ok:
        raise RuntimeError(why)


def measure(origin, token_file, pin, path, manifest, tools, out):
    proof = json.loads(manifest.read_bytes())
    movie_size = proof["file_bytes"]
    late = next(sample for sample in proof["samples"] if sample["name"] == "late")
    check(late["keyframe_offset"] >= proof["target_bytes"], "movie did not cover the target")
    out.mkdir(parents=True, exist_ok=True)
    token = token_file.read_bytes()

    def meter():
        import http.client
        from urllib.parse import urlsplit

        parts = urlsplit(origin)
        check(parts.scheme == "http" and parts.hostname == "127.0.0.1", "use loopback")
        conn = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=15)
        try:
            conn.request(
                "GET", "/v1/meter", headers={"Authorization": "Bearer " + token.decode().strip()}
            )
            result = conn.getresponse()
            check(result.status == 200, "could not read the gateway meter")
            return json.loads(result.read(2048))
        finally:
            conn.close()

    def tool(name, *args):
        before = meter()
        start = time.monotonic()
        result = subprocess.run(
            [tools / name, *args], input=token, stdout=subprocess.PIPE, timeout=225, check=True
        )
        elapsed = time.monotonic() - start
        report = json.loads(result.stdout)
        after = meter()
        check(report["size"] == movie_size, "player size mismatch")
        report["gatewayBytes"] = after["file_bytes"] - before["file_bytes"]
        report["requests"] = after["ranges"] - before["ranges"]
        report["elapsed"] = round(elapsed, 3)
        check(
            report["requests"] > 0 and after["whole_files"] == before["whole_files"],
            "unexpected whole-file request",
        )
        check(
            0 < report["bytesReceived"] <= report["gatewayBytes"] < movie_size,
            "transfer accounting failed",
        )
        (out / (name + ".json")).write_text(json.dumps(report, indent=2) + "\n")
        return report

    url = origin + "/v1/file?" + urlencode({"ref": pin, "path": path})
    decoder = tool("decode", url, str(movie_size), str(late["seconds"]))
    subprocess.run(
        [
            sys.executable,
            ROOT / "scripts/media_lab/verify.py",
            manifest,
            "--sample",
            "late",
            "--playback",
            out / "decode.json",
        ],
        check=True,
    )
    print(
        f"Verified late frame {late['frame']} at {late['seconds']} s with {decoder['bytesReceived']} bytes",
        flush=True,
    )
    player = tool("seek", origin, pin, path, manifest)
    if proof["target_bytes"] >= 2 << 30:
        check(decoder["gatewayBytes"] < movie_size / 100, "cold late seek exceeded 1% of source")
        check(player["gatewayBytes"] < movie_size / 10, "two seeks plus playback exceeded 10%")
    print("Verified displayed frame markers and playback", player, flush=True)
    return {"decode": decoder, "seek": player}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("token_file", type=Path)
    parser.add_argument("pin")
    parser.add_argument("path")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("tools", type=Path)
    parser.add_argument("out", type=Path)
    measure(**vars(parser.parse_args()))
