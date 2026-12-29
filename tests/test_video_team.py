"""Native shared movie review with generated, silent RGB MOVs. See examples/video-team."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

MOVIE = "共享 素材/海岸 01.mov"
INSERT = "共享 素材/片头 02.mov"
PROJECT = "剪辑 工程/短片 01.json"
BRANCH = "editor-a"
FRAME = 128 << 10  # Storage verification frame, independent of the video sample size.
TOOLS = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
FFMPEG = shutil.which("ffmpeg", path=TOOLS)
FFPROBE = shutil.which("ffprobe", path=TOOLS)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


@unittest.skipUnless(os.getenv("DRIFT_BIN") and FFMPEG and FFPROBE, "requires DRIFT_BIN and FFmpeg tools")
class VideoTeam(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(PATH="/usr/bin:/bin", TMPDIR=str(self.root), HOME=str(self.root),
                        OMP_NUM_THREADS="1", DRIFT_PATCH_RECEIPT="1")
        self.binary = Path(os.environ["DRIFT_BIN"]).resolve(strict=True)
        self.cli = [self.binary, "--store", self.root / "store", "--stats"]
        self.stats, self.requests = {}, {}

    def command(self, *args, status=0, label=None):
        p = subprocess.run(args, cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=90)
        self.assertEqual(p.returncode, status, p.stderr[-1000:])
        if label:
            self.stats[label] = json.loads(p.stderr.splitlines()[-1])
        return p.stdout

    def drift(self, *args, **kw):
        return self.command(*self.cli, *args, **kw).decode().strip()

    def movie(self, name, size, count):
        self.command(FFMPEG, "-v", "error", "-nostdin", "-filter_threads", "1", "-f", "lavfi",
                     "-i", f"testsrc2=size={size}:rate=24", "-frames:v", str(count), "-an",
                     "-vf", "noise=alls=8:all_seed=71:allf=t+u,format=rgb24", "-threads:v", "1",
                     "-c:v", "rawvideo", "-map_metadata", "-1", "-movflags", "+faststart", name)

    @contextmanager
    def reviewer(self, pin, label):
        # DRIFT/1 has one outstanding request. The index order defines the file numbers.
        with subprocess.Popen([*self.cli, "serve", pin], cwd=self.root, env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            magic, revision, length = struct.unpack("<8s64sQ", p.stdout.read(80))
            self.assertEqual((magic, revision), (b"DRIFT/1\n", pin.encode()))
            self.assertLess(length, 1 << 20)
            entries = json.loads(p.stdout.read(length))
            self.requests[label] = []

            def read(offset, size):
                self.requests[label].append(dict(offset=offset, length=size))
                p.stdin.write(struct.pack("<QQQ", list(entries).index(MOVIE), offset, size))
                p.stdin.flush()
                self.assertEqual(p.stdout.read(8), struct.pack("<Q", size))
                return p.stdout.read(size)

            yield read, entries[MOVIE]
            p.stdin.close()
            self.assertEqual(p.wait(timeout=10), 0)
            self.stats[label] = json.loads(p.stderr.read().splitlines()[-1])

    def correct_movie(self, base, old, edits):
        # Raw RGB permits exact replacement of a few pixels without changing sample offsets.
        message = "校色 01"
        size = old["size"]
        manifest = self.root / "correction"
        manifest.write_bytes(struct.pack("<8sQQQ", b"PATCH/1\n", size, size, len(edits)) +
                             b"".join(struct.pack("<QQ", start, len(data)) + data for start, data in edits))
        reply = json.loads(self.drift("patch", MOVIE, manifest, "--base", base, "-m", message,
                                      label="correction"))
        report = reply["report"]
        commit = report["commit"]
        self.assertEqual(self.drift("head", "main"), commit)
        updated = json.loads(self.drift("stat", commit, MOVIE))[MOVIE]
        self.assertEqual(updated["size"], size)
        content = sha256(b"astra-content-v1\0")
        for digest, length, *_ in updated["chunks"]:
            content.update(bytes.fromhex(digest) + length.to_bytes(8, "big"))
        parts = [[start, len(data), sha256(data).hexdigest()] for start, data in edits]
        binding = [1, "main", base, commit, message, MOVIE, size, size,
                   updated["mode"], updated["mtime"], content.hexdigest(), parts]
        digest = sha256(json.dumps(binding, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(reply["receipt"], dict(v=1, mode=updated["mode"], mtime=updated["mtime"],
                                               content_id=content.hexdigest(), binding=digest))

        # Compare the receipt's separate pack accounting to both pinned indexes.
        at, spans = 0, set()
        for _, length, pack, offset, _, frames in old["chunks"]:
            unit = FRAME if frames else length
            for start, data in edits:
                # Each 96-byte edit touches at most two verification frames in this fixture.
                for pos in (start, start + len(data) - 1):
                    if at <= pos < at + length:
                        first = (pos - at) // unit * unit
                        spans.add((pack, offset + first, min(unit, length - first)))
            at += length
        previous = {chunk[2] for chunk in old["chunks"]}
        written = {c[2]: c[4] for c in updated["chunks"] if c[2] not in previous}
        self.assertEqual(report["patch_read_bytes"], sum(s[2] for s in spans))
        self.assertEqual(report["patch_write_bytes"], sum(written.values()))
        self.assertEqual(report["patch_pack_puts"], len(written))
        self.assertEqual(report["patch_pack_gets"], len(edits))
        self.assertLess(report["patch_read_bytes"], 1 << 20)
        self.assertLess(report["patch_write_bytes"], 1 << 20)
        # This small tree has one descriptor, one index page and one branch ref.
        counters = self.stats["correction"]
        self.assertEqual(counters["gets"], report["patch_pack_gets"] + 3)
        self.assertEqual(counters["puts"], report["patch_pack_puts"] + 3)
        self.assertGreater(counters["get_bytes"], report["patch_read_bytes"])
        self.assertGreater(counters["put_bytes"], report["patch_write_bytes"])
        return commit, reply

    def test_review_across_publication(self):
        source = self.root / "shared"
        for path in (MOVIE, PROJECT):
            (source / path).parent.mkdir(parents=True)
        movie = source / MOVIE
        self.movie(movie, "640x360", 48)
        size = movie.stat().st_size
        self.assertTrue(24 << 20 <= size <= 40 << 20)
        packets = json.loads(self.command(FFPROBE, "-v", "error", "-select_streams", "v:0",
                                          "-show_entries", "packet=pos,size", "-of", "json", movie))["packets"]
        self.assertEqual(len(packets), 48)
        samples = {}
        with movie.open("rb") as stream:
            for i in (4, 37):
                self.assertEqual(int(packets[i]["size"]), 640 * 360 * 3)
                pos = int(packets[i]["pos"])
                stream.seek(pos)
                samples[i] = pos, stream.read(640 * 360 * 3)
        decoded = self.command(FFMPEG, "-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
                               "-i", movie, "-vf", r"select=eq(n\,4)+eq(n\,37)", "-fps_mode", "passthrough",
                               "-threads:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        self.assertTrue(decoded == b"".join(data for _, data in samples.values()))
        original = dict(fps=24, clips=[MOVIE])
        (source / PROJECT).write_bytes(encode(original))
        base = self.drift("push", source)
        shutil.rmtree(source)
        self.drift("fork", base, BRANCH)

        with self.reviewer(base, "live") as (read, old):
            late, frame = samples[37]
            self.assertEqual(read(late, len(frame)), frame)
            self.movie(self.root / "insert.mov", "160x90", 8)
            batch = self.root / "add.json"
            batch.write_bytes(encode(dict(v=1, ops=[dict(op="create", path=INSERT, source="insert.mov")])))
            asset = self.drift("apply", batch, "-b", BRANCH, "--base", base, label="asset")
            edit = self.root / "project.json"
            edit.write_bytes(encode(dict(fps=24, clips=[INSERT, MOVIE])))
            tip = self.drift("replace", PROJECT, edit, "-b", BRANCH, "--base", asset, label="project")
            self.assertEqual(self.drift("head", "main"), base)
            self.assertEqual(json.loads(self.drift("cat", base, PROJECT)), original)

            edits = [(offset, bytes(b ^ 255 for b in sample[:96])) for offset, sample in samples.values()]
            main, receipt = self.correct_movie(base, old, edits)
            self.assertEqual(read(late, len(frame)), frame)
            merge = ("merge", tip, "--base", main, "--allow-path", PROJECT)
            rejected = json.loads(self.drift(*merge, "--dry-run", status=3))
            self.assertEqual((rejected["status"], rejected["conflicts"]), ("outside-scope", [INSERT]))
            self.drift(*merge, status=3)
            self.assertEqual(self.drift("head", "main"), main)
            merge += ("--allow-path", INSERT)
            preview = json.loads(self.drift(*merge, "--dry-run"))
            self.assertEqual(preview, dict(status="clean", base=main, ancestor=base,
                                           incoming=tip, conflicts=[]))
            self.assertEqual(self.drift("head", "main"), main)
            merged = self.drift(*merge, label="merge")
            self.assertEqual(json.loads(self.drift("log", merged, "--json"))[0]["parents"], [main, tip])
            changes = json.loads(self.drift("diff", main, merged, "--json"))
            self.assertCountEqual(changes, [dict(op="M", path=PROJECT), dict(op="A", path=INSERT)])
            edit.write_bytes(encode(original))
            self.drift("replace", PROJECT, edit, "--base", main, status=3)
            self.assertEqual(self.drift("head", "main"), merged)
            self.assertEqual(self.drift("head", BRANCH), tip)
            self.assertEqual(json.loads(self.drift("cat", merged, PROJECT))["clips"], [INSERT, MOVIE])
            self.assertEqual(self.command(*self.cli, "cat", merged, INSERT),
                             (self.root / "insert.mov").read_bytes())
            self.assertEqual(self.drift("stat", merged, MOVIE), self.drift("stat", main, MOVIE))
            # Frame 4 was never requested before the merge. Check both cached and cold reads.
            for offset, sample in samples.values():
                self.assertEqual(read(offset, len(sample)), sample)

        frames = {}
        with self.reviewer(merged, "fresh") as (read, _):
            for (i, (offset, sample)), (_, update) in zip(samples.items(), edits):
                corrected = read(offset, len(sample))
                self.assertEqual(corrected, update + sample[len(update):])
                frames[i] = dict(offset=offset, size=len(sample), original=sha256(sample).hexdigest(),
                                 corrected=sha256(corrected).hexdigest())
        with self.reviewer(base, "once") as (read, _):
            for offset, sample in samples.values():
                self.assertEqual(read(offset, len(sample)), sample)
        for field in ("gets", "get_bytes"):
            self.assertEqual(self.stats["live"][field], self.stats["once"][field])
        for label in ("live", "fresh"):
            self.assertLess(self.stats[label]["get_bytes"], size // 4)
            self.assertEqual(self.stats[label]["puts"], 0)
        print(json.dumps(dict(
            native=self.drift("--version"), binary_sha256=sha256(self.binary.read_bytes()).hexdigest(),
            ffmpeg=self.command(FFMPEG, "-version").decode().split()[2],
            movie=MOVIE, movie_bytes=size, frames=frames, requests=self.requests,
            project=PROJECT, insert=INSERT, correction_bytes=sum(len(part) for _, part in edits),
            base=base, asset=asset, fork_tip=tip, corrected=main, merged=merged,
            patch=receipt, stale_exit=3, rejected_scope=rejected["conflicts"], changes=changes,
            stats=self.stats), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    unittest.main()
