"""Replay the 0.7.2 startup diagnostic on macOS. No external media or endpoint."""
import json
import mmap
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
PLAYBACK = ROOT / "mac/Playback"
REVISION = "ae12dee44fe26dc84895a2bbd84b2e5192a4647f"
sys.path.insert(0, str(PLAYBACK / "Tests"))
from test_playback import Gateway, TARGET


def build(work, env):
    # Pin the loader so later production changes don't change the baseline.
    def source(name):
        path = f"{REVISION}:mac/Playback/Sources/{name}.swift"
        return subprocess.check_output(["git", "show", path], cwd=ROOT, env=env, text=True)

    loader = source("AstraVideo")
    (work / "VideoRanges.swift").write_text(source("VideoRanges"))
    for binary in ["plain", "probe"]:
        if binary == "probe":
            for marker, event in [
                ("read.request.finishLoading()", 'trace("finish", read.data.requestedOffset, read.end - read.data.requestedOffset)'),
                ("deferred += 1", 'trace("defer")'),
                ("task.resume()", 'trace("get")'),
                ("traffic.verify(active.range)", 'trace("verified", read.data.requestedOffset, Int64(active.range.count))'),
            ]:
                if loader.count(marker) != 1:
                    raise ValueError(marker)
                loader = loader.replace(marker, event + "\n" + marker)
        (work / "AstraVideo.swift").write_text(loader)
        subprocess.run(["swiftc", "-j", "1", "-swift-version", "5", "-target",
                        f"{platform.machine()}-apple-macosx14.0", "-module-cache-path", work / "modules",
                        "AstraVideo.swift", "VideoRanges.swift", HERE.with_suffix(".swift"), "-o", binary],
                       cwd=work, env=env, check=True, timeout=90)


def fixture(movie, env):
    subprocess.run(("ffmpeg -v error -nostdin -f lavfi -i testsrc2=size=1920x1080:rate=30:duration=20 "
                    "-f lavfi -i anoisesrc=c=pink:d=20:r=48000:s=405:a=0.001 "
                    "-c:v libx264 -preset ultrafast -threads:v 2 -pix_fmt yuv420p "
                    "-b:v 28800k -minrate 28800k -maxrate 28800k -bufsize 14400k -g 60 -bf 2 "
                    "-x264-params nal-hrd=cbr:force-cfr=1:scenecut=0 -c:a aac -b:a 128k -ac 2 "
                    "-ar 48000 -t 20 -map_metadata -1 -fs 84000000").split() + [movie],
                   check=True, env=env, timeout=60)
    data = subprocess.check_output(["ffprobe", "-v", "error", "-show_packets", "-show_entries",
                                    "packet=stream_index,pos,size,pts_time", "-of", "json", movie],
                                   env=env, timeout=15)
    return {int(p["pos"]): (int(p["size"]), p["stream_index"], float(p["pts_time"]))
            for p in json.loads(data)["packets"]}


def hide_audio(movie, packets):
    # The generated MP4 has its index after the payload. Only the private map changes.
    def children(start, end):
        while start < end:
            size = int.from_bytes(movie[start:start + 4], "big")
            if not 8 <= size <= end - start:
                raise ValueError("Expected ordinary MP4 boxes")
            yield movie[start + 4:start + 8], start + 8, start + size
            start += size

    index, = [(a, b) for k, a, b in children(0, len(movie)) if k == b"moov"]
    if index[0] - 8 < max(p + n for p, (n, _, _) in packets.items()):
        raise ValueError("Expected tail index")
    offset, = [a - 4 for k, a, b in children(*index) if k == b"trak"
               for m, x, y in children(a, b) if m == b"mdia"
               for h, c, d in children(x, y) if h == b"hdlr" and movie[c + 8:c + 12] == b"soun"]
    movie[offset:offset + 4] = b"free"


def summarize(log, packets):
    events = sorted((int(t), k, int(a), int(b)) for t, k, a, b in map(str.split, log.splitlines()))
    marks = {k: (t, a) for t, k, a, _ in events}
    play, first = marks["play"][0], marks["first"][0]
    result = dict(picture_ms=round((marks["picture"][0] - play) / 1e6, 3),
                  first_ms=round((first - play) / 1e6, 3), unique_first=marks["first"][1],
                  unique_4s=marks["stop"][1])
    if "get" not in marks:
        return result
    samples = [set(), set()]
    counts = [0, 0]
    busy = audio_gets = audio_bytes = deferred = 0
    start = None
    for t, k, offset, n in events:
        if t >= first:
            break
        if k == "get":
            if start is not None:
                raise ValueError("Incomplete transfer in startup trace")
            start = max(play, t)
        if k == "verified":
            busy += max(0, t - start)
            start = None
            if t >= play and offset in packets and packets[offset][1] == 1:
                audio_gets += 1
                audio_bytes += n
        if t >= play and k == "defer":
            deferred += 1
        if t >= play and k == "finish" and offset in packets:
            stream = packets[offset][1]
            counts[stream] += 1
            end = offset + n
            while offset < end:
                size, track, _ = packets[offset]
                if track != stream or offset + size > end:
                    raise ValueError("Unexpected packet layout")
                samples[track].add(offset)
                offset += size
    if start is not None:
        busy += first - start
    return dict(result, startup_busy_ms=round(busy / 1e6, 3), startup_deferrals=deferred,
                video_finished=counts[0], audio_finished=counts[1], audio_gets=audio_gets,
                audio_get_bytes=audio_bytes, audio_packet_bytes=sum(packets[p][0] for p in samples[1]),
                latest_pts=[max((packets[p][2] for p in s), default=None) for s in samples])


def run(work, env, packets, delay, mode):
    class Delayed(Gateway):
        def do_GET(self):
            if delay:
                time.sleep(delay / 1000)
            super().do_GET()

    with (work / "movie.mp4").open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY) as movie:
        if mode == "noaac":
            hide_audio(movie, packets)
        with ThreadingHTTPServer(("127.0.0.1", 0), Delayed) as server:
            server.daemon_threads = False  # Join outstanding GETs before closing the map.
            server.movie, server.reads, server.paths, server.fault = movie, [], [], None
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                binary = work / ("plain" if mode == "plain" else "probe")
                url = f"http://127.0.0.1:{server.server_port}{TARGET}"
                log = subprocess.check_output([binary, url, str(len(movie)), mode], cwd=work, env=env,
                                              text=True, input="loopback-fixture\n", timeout=32)
                return dict(delay_ms=delay, mode=mode, **summarize(log, packets))
            finally:
                server.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="av-startup-") as folder:
        work = Path(folder)
        env = dict(PATH=os.environ["PATH"], HOME=folder, CFFIXED_USER_HOME=folder,
                   TMPDIR=folder + "/", GIT_NO_LAZY_FETCH="1", NO_PROXY="127.0.0.1,localhost,::1")
        build(work, env)
        movie = work / "movie.mp4"
        packets = fixture(movie, env)
        cases = [(0, "trace"), (40, "trace"), (80, "trace"), (80, "trace"),
                 (80, "plain"), (80, "unobserved"), (80, "noaac")]
        print(json.dumps(dict(loader_revision=REVISION, movie_bytes=movie.stat().st_size,
                              runs=[run(work, env, packets, *case) for case in cases]), indent=2))
