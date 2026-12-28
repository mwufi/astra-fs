#!/usr/bin/env python3
"""Publish a local MOV or MP4 and a seekable H.264 preview to Astra FS.

Set ASTRA_URL and ASTRA_TOKEN_FILE as for astra.py. Resume with the same
base (--base ID or --base-from DIR), message, source bytes and encoder.
"""

import argparse
import contextlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import astra
else:
    # Python -I omits the script directory. Load only our sibling client.
    import importlib.util

    client = Path(__file__).resolve().with_name("astra.py")
    if not client.is_file():
        raise SystemExit("astra-video: place astra.py beside astra_video.py")
    spec = importlib.util.spec_from_file_location("astra", client)
    astra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(astra)
    if not hasattr(astra, "add_upload_base"):
        raise SystemExit("astra-video: copy astra.py and astra_video.py from the same revision")

PREVIEWS = ".astra-previews"
SCALE = (
    "scale=w='min(iw,if(gte(iw,ih),1280,720))':h='min(ih,if(gte(iw,ih),720,1280))'"
    ":force_original_aspect_ratio=decrease:force_divisible_by=2"
)


def preview_path(path, identity):
    astra.require(
        isinstance(identity, str) and astra.COMMIT.fullmatch(identity),
        "gateway must provide a valid file content_id",
    )
    parent, slash, _ = path.rpartition("/")
    return astra.relative(f"{parent}{slash}{PREVIEWS}/{identity}.mp4")


def encode(source, output):
    # Feed an already open, seekable regular file to the MOV demuxer. Neither a
    # filename nor protocols for opening network URLs or side files are available.
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-n", "-xerror"]
    cmd += ["-abort_on", "empty_output+empty_output_stream", "-protocol_whitelist", "fd"]
    cmd += ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-threads", "2"]
    cmd += ["-i", "fd:", "-map", "0:V:0", "-map", "0:a:0?", "-map_chapters", "-1"]
    cmd += ["-map_metadata", "-1", "-map_metadata:s", "-1", "-bitexact"]
    cmd += ["-filter_threads", "1", "-vf", SCALE, "-fps_mode:v", "passthrough"]
    # Keep rate control independent of frame-thread scheduling on an identical retry.
    cmd += ["-c:v", "libx264", "-threads:v", "1", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    cmd += ["-b:v", "1000k", "-maxrate:v", "1400k", "-bufsize:v", "1400k"]
    cmd += ["-force_key_frames:v", "expr:gte(t,n_forced)", "-forced-idr", "1", "-sc_threshold", "0"]
    cmd += ["-c:a", "aac", "-b:a", "96k", "-ac", "2", "-ar", "48000"]
    # Group each track's packets on disk so AAC read-ahead crosses fewer video pages.
    # This muxer option is in microseconds and leaves keyframes and timestamps alone.
    cmd += ["-chunk_duration", "4000000"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", output.name]
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(output.parent), "LANG": "C"}
    try:
        result = subprocess.run(
            cmd, stdin=source, stdout=subprocess.DEVNULL, env=env, cwd=output.parent, check=False
        )
    except FileNotFoundError:
        raise astra.Error("install FFmpeg with libx264 and the fd protocol") from None
    astra.require(
        result.returncode == 0 and output.stat().st_size > 0,
        "preview encoding failed, check the local movie and FFmpeg build",
    )


def publish(api, args):
    astra.branch(args.branch)
    args.base = astra.resolve_base(api, args.base)
    path = astra.relative(args.path)
    astra.require(
        path.lower().endswith((".mp4", ".mov", ".m4v")) and PREVIEWS not in path.split("/"),
        "choose an MP4, MOV or M4V path outside the preview directory",
    )
    proposed = preview_path(path, "0" * 64)
    grant = api.json("access")
    prefix = grant["subtree"]
    astra.require(
        grant["branch"] in ("*", args.branch)
        and (prefix is None or all(p.startswith(prefix + "/") for p in (path, proposed))),
        "the token must allow writing the movie and its sibling preview directory",
    )
    with (
        astra.regular(args.source) as source,
        tempfile.TemporaryDirectory(prefix="astra-video-") as tmp,
    ):
        info = os.fstat(source.fileno())
        astra.require(not os.path.samestat(info, api.token_stat), "invalid video source")
        astra.require(info.st_size <= grant["max_upload"], "source exceeds gateway upload limit")

        def unchanged():
            current = os.stat(args.source, follow_symlinks=False)
            astra.require(
                astra.stamp(current) == astra.stamp(info), "source changed during publication"
            )

        output = Path(tmp) / "preview.mp4"
        encode(source, output)
        unchanged()
        size = output.stat().st_size
        astra.require(size <= grant["max_upload"], "preview exceeds gateway upload limit")
        print(f"encoded {size} preview bytes", file=sys.stderr, flush=True)
        original = astra.push(api, args)
        print(f"original commit {original}", file=sys.stderr, flush=True)
        entries = api.tree(original)["entries"]
        entry = next((e for e in entries if e["path"] == path), None)
        astra.require(
            entry and entry["kind"] == "file" and entry["size"] == info.st_size,
            "original movie missing or size mismatch",
        )
        remote = preview_path(path, entry.get("content_id"))
        unchanged()
        preview = argparse.Namespace(
            branch=args.branch,
            base=original,
            source=output,
            path=remote,
            message="Publish H.264 preview",
        )
        return astra.push(api, preview)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("source", type=Path)
    parser.add_argument("path", metavar="REMOTE_PATH")
    astra.add_upload_base(parser, required=True)
    parser.add_argument("-b", "--branch", default=os.getenv("ASTRA_BRANCH", "main"))
    parser.add_argument("-m", "--message", help="original movie commit message")
    args = parser.parse_args()
    try:
        with contextlib.closing(
            astra.Gateway(os.getenv("ASTRA_URL"), os.getenv("ASTRA_TOKEN_FILE"))
        ) as api:
            print(publish(api, args))
        return 0
    except (astra.Error, OSError) as exc:
        print(f"astra-video: {exc}", file=sys.stderr)
        return 3 if isinstance(exc, astra.Conflict) else 1
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        print("astra-video: invalid URL, metadata or gateway response", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("astra-video: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
