"""Generate Tide, a silent seekable MP4 with a proof of source frames and playable bytes."""

import argparse
import hashlib
import json
import os
import struct
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path

import scene
from verify import (
    FRAME_BYTES,
    HEIGHT,
    RGB_TOLERANCE,
    SCHEMA,
    WIDTH,
    colors,
    decode,
    frame_id,
    require,
    seek,
)

MIB = 1 << 20
GOP = 5


def encode(path, target):
    # Leave enough room for the final late GOP beyond the requested payload.
    filters = (
        f"scale={WIDTH}:{HEIGHT}:flags=bicubic,format=yuv420p,setsar=1,"
        "noise=c0s=16:c0_seed=31337:c0f=t+u,"
        "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
    )
    cmd = ["ffmpeg", "-v", "error", "-n", "-f", "rawvideo", "-pix_fmt", "yuv444p"]
    cmd += ["-s", f"{scene.W}x{scene.H}", "-r", str(scene.FPS), "-i", "pipe:0"]
    cmd += ["-an", "-filter_threads", "1", "-vf", filters, "-c:v", "libx264"]
    cmd += ["-preset", "ultrafast", "-threads:v", "4", "-level:v", "5.1"]
    cmd += ["-qp", "5", "-g", str(GOP), "-bf", "0", "-sc_threshold", "0"]
    cmd += ["-movflags", "+faststart", "-fs", str(target + 6 * MIB), path]
    encoder = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        with encoder:
            for frame in scene.frames():
                encoder.stdin.write(frame)
    except BrokenPipeError:
        # FFmpeg closes the input when -fs has been reached.
        pass
    require(encoder.returncode == 0, f"ffmpeg exited with status {encoder.returncode}")


def boxes(path):
    size = path.stat().st_size
    result = {}
    with path.open("rb") as movie:
        while movie.tell() < size:
            start = movie.tell()
            length, tag = struct.unpack(">I4s", movie.read(8))
            if length == 1:
                length = struct.unpack(">Q", movie.read(8))[0]
            end = start + length
            require(
                movie.tell() <= end <= size and tag not in result, f"invalid {tag} box"
            )
            result[tag] = (start, movie.tell(), end)
            movie.seek(end)
    require(result[b"moov"][2] <= result[b"mdat"][0], "MP4 index follows media")
    return result


def packets_for(path):
    fields = (
        "stream=width,height,codec_name,pix_fmt,avg_frame_rate,time_base,duration_ts,"
        "color_space,nal_length_size:packet=pts,pos,size,flags"
    )
    cmd = ["ffprobe", "-v", "error", "-show_entries", fields, "-of", "json", path]
    probe = json.loads(subprocess.check_output(cmd))
    (stream,) = probe["streams"]
    packets = probe["packets"]
    require(
        stream["codec_name"] == "h264" and stream["pix_fmt"] == "yuv420p", "wrong codec"
    )
    require((stream["width"], stream["height"]) == (WIDTH, HEIGHT), "wrong dimensions")
    require(
        stream["color_space"] == "bt709" and int(stream["nal_length_size"]) == 4,
        "wrong format",
    )
    require(Fraction(stream["avg_frame_rate"]) == scene.FPS, "wrong frame rate")
    ticks = Fraction(1, scene.FPS) / Fraction(stream["time_base"])
    require(stream["duration_ts"] == len(packets) * ticks, "wrong duration")
    require(10 <= len(packets) <= 1 << scene.BIT_COUNT, "unsupported frame count")
    for i, packet in enumerate(packets):
        require(packet["pts"] == i * ticks, f"wrong timestamp for frame {i}")
        require(("K" in packet["flags"]) == (i % GOP == 0), f"wrong keyframe at {i}")
    return packets


def payload(path, boxes, packets):
    # Count only coded slice NALs. Length prefixes, SEI, MP4 metadata and any
    # non-picture bytes do not contribute to the requested minimum.
    _, start, end = boxes[b"mdat"]
    digest = hashlib.sha256()
    coded = 0
    with path.open("rb") as movie:
        digest.update(movie.read(start))
        for packet in packets:
            require(movie.tell() == int(packet["pos"]), "non-contiguous video")
            data = movie.read(int(packet["size"]))
            digest.update(data)
            pos = 0
            picture = 0
            while pos < len(data):
                length, header = struct.unpack_from(">IB", data, pos)
                require(length and pos + 4 + length <= len(data), "invalid AVC unit")
                if (header & 31) in (1, 5):
                    picture += length
                pos += 4 + length
            require(picture > 0, "packet has no picture")
            coded += picture
        require(movie.tell() == end == path.stat().st_size, "unaccounted media bytes")
    return coded, digest.hexdigest()


def references(path, packets):
    count = len(packets)
    # The late frame depends on a keyframe and is distinct from the last frame.
    late = (count - 3) // GOP * GOP + 1
    chosen = {
        "start": 0,
        "middle": min(late - 1, count // 2),
        "late": late,
        "last": count - 1,
    }
    raw = decode(path, list(chosen.values()))
    samples = []
    for i, (name, index) in enumerate(chosen.items()):
        data = raw[i * FRAME_BYTES : (i + 1) * FRAME_BYTES]
        require(frame_id(data) == index, f"incorrect source frame {index}")
        packet = packets[index]
        sample = dict(
            name=name,
            frame=index,
            seconds=index / scene.FPS,
            keyframe_offset=int(packets[index - index % GOP]["pos"]),
            packet_offset=int(packet["pos"]),
            packet_bytes=int(packet["size"]),
            yuv420p_sha256=hashlib.sha256(data).hexdigest(),
            **colors(data),
        )
        seek(path, sample)
        samples.append(sample)
    return samples


def generate(path, target):
    start = time.monotonic()
    encode(path, target)
    elapsed = time.monotonic() - start
    atoms = boxes(path)
    packets = packets_for(path)
    coded, digest = payload(path, atoms, packets)
    require(coded >= target, f"only {coded} coded bytes for {target} requested")
    samples = references(path, packets)
    require(samples[-2]["keyframe_offset"] >= target, "late keyframe is too early")
    # Reference digest for a one-byte File Provider request with 4 KiB alignment.
    offset = samples[-2]["keyframe_offset"] // 4096 * 4096
    with path.open("rb") as movie:
        movie.seek(offset)
        page = movie.read(4096)
    proof = {
        "schema": SCHEMA,
        "provider_page": {"offset": offset, "length": len(page), "sha256": hashlib.sha256(page).hexdigest()},
        "file_bytes": path.stat().st_size,
        "sha256": digest,
        "target_bytes": target,
        "video_bytes": coded,
        "packet_bytes": sum(int(p["size"]) for p in packets),
        "codec": "h264",
        "pixel_format": "yuv420p",
        "color_space": "bt709",
        "width": WIDTH,
        "height": HEIGHT,
        "fps": scene.FPS,
        "frame_count": len(packets),
        "duration_seconds": len(packets) / scene.FPS,
        "gop_frames": GOP,
        "moov_offset": atoms[b"moov"][0],
        "mdat_offset": atoms[b"mdat"][0],
        "rgb_tolerance": RGB_TOLERANCE,
        "samples": samples,
    }
    return proof, elapsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("movie", type=Path)
    parser.add_argument(
        "--manifest", type=Path, help="defaults to the movie path with .json suffix"
    )
    parser.add_argument(
        "--mib", type=int, default=2048, help="minimum coded picture MiB (1 to 16384)"
    )
    args = parser.parse_args()
    movie = args.movie.absolute()
    manifest = args.manifest or movie.with_suffix(".json")
    if movie.suffix.lower() != ".mp4" or not 1 <= args.mib <= 16384:
        parser.error("use an .mp4 output and --mib between 1 and 16384")
    if movie == manifest.absolute() or movie.exists() or manifest.exists():
        parser.error("use two distinct, unused output paths")
    for parent in (movie.parent, manifest.parent):
        parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with tempfile.TemporaryDirectory(dir=movie.parent) as tmp:
        source = Path(tmp) / "tide.mp4"
        proof, elapsed = generate(source, args.mib * MIB)
        os.link(source, movie)
        with manifest.open("x") as output:
            json.dump(proof, output, indent=2)
            output.write("\n")
    print(
        json.dumps(
            {
                "manifest": str(manifest),
                "file_bytes": proof["file_bytes"],
                "video_bytes": proof["video_bytes"],
                "frames": proof["frame_count"],
                "encode_seconds": round(elapsed, 3),
                "total_seconds": round(time.monotonic() - start, 3),
            }
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        KeyError,
        ValueError,
        struct.error,
        subprocess.CalledProcessError,
    ) as exc:
        raise SystemExit(f"Generation failed: {exc}") from exc
