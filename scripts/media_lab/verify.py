"""Check exact FFmpeg seeks or compare an AVFoundation playback report."""

import argparse
import hashlib
import json
import math
import subprocess
from pathlib import Path

from scene import BIT_COUNT, BIT_STEP, BIT_X, BIT_Y, FPS, H, W

WIDTH, HEIGHT = 2 * W, 2 * H
FRAME_BYTES = WIDTH * HEIGHT * 3 // 2
RGB_TOLERANCE = 24
SCHEMA = "astra-tide-v1"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def decode(path, frames):
    """Sequential source decode for a list, independent input seek for a single frame."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "4"]
    if isinstance(frames, int):
        cmd += ["-ss", f"{frames / FPS:.2f}"]
    cmd += ["-i", path.absolute(), "-filter_threads", "1"]
    if isinstance(frames, int):
        cmd += ["-frames:v", "1"]
        count = 1
    else:
        select = "+".join(f"eq(n,{n})" for n in frames)
        cmd += ["-vf", f"select='{select}'", "-fps_mode", "passthrough"]
        count = len(frames)
    raw = subprocess.check_output(
        cmd + ["-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"]
    )
    require(len(raw) == count * FRAME_BYTES, f"unexpected decode length for {frames}")
    return raw


def frame_id(raw):
    # Read the centers of the signal lights directly on the luma plane.
    value = 0
    for bit in range(BIT_COUNT):
        x, y = 2 * (BIT_X + bit * BIT_STEP), 2 * BIT_Y
        luminance = (
            sum(
                sum(raw[row * WIDTH + x - 4 : row * WIDTH + x + 4])
                for row in range(y - 4, y + 4)
            )
            / 64
        )
        require(luminance > 180 or luminance < 130, "ambiguous frame identifier")
        if luminance > 180:
            value |= 1 << bit
    return value


def colors(raw):
    cmd = ["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p"]
    cmd += ["-s", f"{WIDTH}x{HEIGHT}", "-i", "pipe:0", "-filter_threads", "1"]
    cmd += ["-vf", "scale=in_color_matrix=bt709:in_range=tv:out_range=full"]
    cmd += ["-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    rgb = subprocess.check_output(cmd, input=raw)

    def mean(x, y):
        values = b"".join(
            rgb[3 * (i * WIDTH + x - 8) : 3 * (i * WIDTH + x + 8)]
            for i in range(y - 8, y + 8)
        )
        return [round(sum(values[c::3]) / 256) for c in range(3)]

    points = [(160, 120), (960, 240), (320, 360), (640, 540), (1120, 600)]
    return {
        "center_rgb": mean(WIDTH // 2, HEIGHT // 2),
        "patches": [{"x": x, "y": y, "rgb": mean(x, y)} for x, y in points],
    }


def seek(path, sample):
    frame = sample["frame"]
    raw = decode(path, frame)
    require(frame_id(raw) == frame, f"seek returned the wrong frame at {frame}")
    require(
        hashlib.sha256(raw).hexdigest() == sample["yuv420p_sha256"],
        f"pixel mismatch at {frame}",
    )


def check_color(actual, expected, frame):
    require(
        len(actual) == len(expected) == 3 and all(0 <= x <= 255 for x in actual),
        "invalid RGB sample",
    )
    delta = max(abs(a - e) for a, e in zip(actual, expected))
    require(
        delta <= RGB_TOLERANCE, f"frame {frame} RGB {actual} differs from {expected}"
    )
    return delta


def compare(proof, playback, samples):
    require(playback["size"] == proof["file_bytes"], "playback file size mismatch")
    require(playback["frames"], "empty playback report")
    by_frame = {s["frame"]: s for s in proof["samples"]}
    checked = []
    for item in playback["frames"]:
        requested = item["requestedSeconds"]
        frame = round(requested * FPS)
        require(frame in by_frame, f"no reference for seek to {requested}")
        sample = by_frame[frame]
        for key in ["requestedSeconds", "actualSeconds"]:
            require(
                math.isclose(item[key], sample["seconds"], abs_tol=0.0001),
                f"wrong {key}",
            )
        require(
            (item["width"], item["height"]) in [(WIDTH, HEIGHT), (W, H)],
            "wrong image size",
        )
        delta = check_color(item["centerRGB"], sample["center_rgb"], frame)
        checked.append({"name": sample["name"], "frame": frame, "max_rgb_error": delta})
    require(
        {s["name"] for s in samples} <= {s["name"] for s in checked},
        "missing requested sample",
    )
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("movie", nargs="?", type=Path, help="local or mounted file")
    parser.add_argument(
        "--playback", type=Path, help="compare a Mac playback JSON instead of seeking"
    )
    parser.add_argument(
        "--sample", action="append", help="specific sample name, repeatable"
    )
    parser.add_argument(
        "--hash", action="store_true", help="also read and hash the entire movie"
    )
    args = parser.parse_args()
    if bool(args.movie) == bool(args.playback) or (args.hash and not args.movie):
        parser.error(
            "give a movie path or --playback, and use --hash only with a movie"
        )
    proof = json.loads(args.manifest.read_text())
    require(proof["schema"] == SCHEMA, "incompatible media proof")
    require(
        (proof["width"], proof["height"], proof["fps"]) == (WIDTH, HEIGHT, FPS),
        "wrong format",
    )
    require(proof["rgb_tolerance"] == RGB_TOLERANCE, "wrong RGB tolerance")
    samples = proof["samples"]
    require(
        [s["name"] for s in samples] == ["start", "middle", "late", "last"],
        "invalid samples",
    )
    for sample in samples:
        require(
            sample["seconds"] == sample["frame"] / FPS, "incorrect sample timestamp"
        )
    if args.sample:
        by_name = {s["name"]: s for s in samples}
        samples = [by_name[name] for name in args.sample]
    if args.playback:
        checked = compare(
            proof, json.loads(args.playback.read_text()), samples if args.sample else []
        )
    else:
        require(args.movie.stat().st_size == proof["file_bytes"], "movie size mismatch")
        checked = []
        for sample in samples:
            seek(args.movie, sample)
            checked.append({"name": sample["name"], "frame": sample["frame"]})
        if args.hash:
            digest = hashlib.sha256()
            with args.movie.open("rb") as movie:
                while block := movie.read(1 << 20):
                    digest.update(block)
            require(digest.hexdigest() == proof["sha256"], "wrong file hash")
    print(json.dumps({"verified": checked, "full_hash": args.hash}))


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
    ) as exc:
        raise SystemExit(f"Verification failed: {exc}") from exc
