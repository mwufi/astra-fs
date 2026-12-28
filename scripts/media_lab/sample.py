"""Make a 24-second Tide preview for a local sample workspace."""

import argparse
import itertools
import json
import os
import subprocess
import tempfile
from pathlib import Path

import scene

SECONDS = 24


def night_palette():
    inks = [
        "efffff",
        "6b83c5",
        "fff6e1",
        "464694",
        "2b3271",
        "1a2352",
        "0a1434",
        "435883",
    ]
    sky = ["060e2a", "132254", "2f4184", "5e68aa", "db94ac"]
    moon = ["f1fcff", "b3edff", "8cc4f5", "8594f0"]
    return (
        scene.palette(sky)[:168]
        + list(scene.ramp(moon, 64))
        + [bytes.fromhex(c) for c in inks]
    )


def palettes():
    # The sunset cools to moonlight, followed by turquoise and apricot dawn.
    dusk = scene.palette(["25224b", "564785", "c86691", "ff926e", "ffdf82"])
    amber = scene.palette(["303767", "995691", "f77c69", "ffb455", "ffeda2"])
    night = night_palette()
    stops = [
        (0, dusk),
        (6, amber),
        (12, night),
        (16, night),
        (21, scene.palette(scene.MORNING)),
        (SECONDS, dusk),
    ]
    for (start, a), (end, b) in itertools.pairwise(stops):
        length = (end - start) * scene.FPS
        for n in range(length):
            t = n / length
            weight = t * t * (3 - 2 * t)
            yield scene.planes([scene.blend(x, y, weight) for x, y in zip(a, b)])


def meteors(image, n):
    # Each brief streak grows and then leaves a fading tail in the night sky.
    for start, x, y in [(295, 222, 24), (334, 509, 34), (368, 395, 18)]:
        age = n - start
        if 0 <= age < 27:
            for i in range(max(0, age * 6 - 42), min(120, age * 6)):
                pos = (y + i // 2) * scene.W + x - i
                image[pos] = 232 if age * 6 - i < 12 else 233


def encode(path):
    filters = (
        "scale=1280:720:flags=bicubic,format=yuv420p,setsar=1,gblur=sigma=0.55,"
        "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
    )
    cmd = ["ffmpeg", "-v", "error", "-n", "-f", "rawvideo", "-pix_fmt", "yuv444p"]
    cmd += ["-s", f"{scene.W}x{scene.H}", "-r", str(scene.FPS), "-i", "pipe:0"]
    cmd += ["-an", "-filter_threads", "1", "-vf", filters, "-c:v", "libx264"]
    # Keep rate control independent of frame-thread scheduling across repeated builds.
    cmd += ["-threads:v", "1", "-preset", "slow", "-tune", "animation", "-crf", "18"]
    cmd += ["-refs", "4", "-bf", "3", "-level:v", "3.1"]
    cmd += ["-maxrate", "620k", "-bufsize", "1024k", "-g", str(scene.FPS)]
    cmd += ["-sc_threshold", "0", "-movflags", "+faststart", path]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as encoder:
        for n, (tables, image) in enumerate(zip(palettes(), scene.landscapes())):
            meteors(image, n)
            for table in tables:
                encoder.stdin.write(image.translate(table))
    if encoder.returncode:
        raise ValueError(f"ffmpeg exited with status {encoder.returncode}")
    if path.stat().st_size >= 5 << 20:
        raise ValueError("the preview exceeded the 5 MiB budget")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("movie", type=Path, metavar="OUTPUT.mp4")
    movie = parser.parse_args().movie.absolute()
    if movie.suffix.lower() != ".mp4" or movie.exists():
        parser.error("choose an unused .mp4 output path")
    movie.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=movie.parent) as tmp:
        source = Path(tmp) / "Tide.mp4"
        encode(source)
        os.link(source, movie)
    print(
        json.dumps(
            {
                "movie": str(movie),
                "file_bytes": movie.stat().st_size,
                "seconds": SECONDS,
            }
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Preview failed: {exc}") from exc
