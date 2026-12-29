"""Bundle the pinned source and matching Linux CLI from one trusted extended Boat run."""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def checked_inputs(lab):
    report = json.loads((lab / "summary.json").read_bytes())
    revision = report["revision"]
    if report["passed"] is not True or not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("expected a passing lab and a full Git revision")
    peers = report["peers"]
    if (
        [p["peer"] for p in peers] != ["a", "b"]
        or sorted(p["race_status"] for p in peers) != [0, 3]
        or peers[0]["integrated"] != peers[1]["integrated"]
        or report.get("selfhost") != json.loads((lab / "selfhost.json").read_bytes())
        or not re.fullmatch("[a-f0-9]{64}", report["selfhost"]["published"])
    ):
        raise ValueError("incomplete two-guest or self-host result")
    binary = (lab / "drift-linux-x86_64").read_bytes()
    if (
        binary[:6] != b"\x7fELF\x02\x01"
        or binary[18:20] != b"\x3e\x00"
        or digest(binary) != report["binary_sha256"]
        or any(p["binary_sha256"] != report["binary_sha256"] for p in peers)
    ):
        raise ValueError("expected the verified Linux x86-64 executable from both guests")
    archive = git("archive", "--format=tar", revision)
    if digest(archive) != report["archive_sha256"]:
        raise ValueError("Git archive differs from the one received by the guests")
    return revision, binary, archive


def sources(archive):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as reader:
        for entry in reader:
            if entry.isdir():
                continue
            name = entry.name
            if (
                not entry.isfile()
                or not re.fullmatch(r"[a-zA-Z0-9._/-]+", name)
                or any(part in ("", ".", "..") for part in name.split("/"))
                or name in ("drift", "REVISION", "QUICKSTART.md", "SHA256SUMS")
                or name in files
            ):
                raise ValueError(f"unsupported package member {name!r}")
            files[name] = reader.extractfile(entry).read(), 0o755 if entry.mode & 0o111 else 0o644
    return files


def build(lab, *, agent=False):
    revision, binary, archive = checked_inputs(lab)
    files = sources(archive)
    spec = files["package.blood"][0].decode()
    version = re.search(r'\bversion: "([0-9]+\.[0-9]+\.[0-9]+)"', spec)
    if not version or "LICENSE" not in files or "legal/BLOOD-LICENSE" not in files:
        raise ValueError("missing package version or license notices")
    stamp = int(git("show", "-s", "--format=%ct", revision))
    if agent:
        name = f"astra-fs-{version[1]}-agent"
        include = (
            "LICENSE", "scripts/astra.py", "scripts/astra_video.py", "scripts/astra_sync.py",
            "docs/AGENT-KIT.md", "docs/SYNC.md", "docs/SYNC-RECOVERY.md",
        )
        if not all(path in files for path in include):
            raise ValueError("missing client or agent kit guide")
        files = {path: files[path] for path in include}
        files["README.md"] = files.pop("docs/AGENT-KIT.md")
        files["SYNC.md"] = files.pop("docs/SYNC.md")
        files["SYNC-RECOVERY.md"] = files.pop("docs/SYNC-RECOVERY.md")
    else:
        name = f"astra-fs-{version[1]}-linux-x86_64"
        files["drift"] = binary, 0o755
        files["QUICKSTART.md"] = quickstart(revision, digest(binary)).encode(), 0o644
    files["REVISION"] = (revision + "\n").encode(), 0o644
    sums = "".join(f"{digest(data)}  {path}\n" for path, (data, _) in sorted(files.items()))
    files["SHA256SUMS"] = sums.encode(), 0o644
    result = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=result, mode="wb", filename="", mtime=stamp, compresslevel=9) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar,
    ):
        for path, (data, mode) in sorted(files.items()):
            entry = tarfile.TarInfo(f"{name}/{path}")
            entry.size = len(data)
            entry.mode = mode
            entry.mtime = stamp
            tar.addfile(entry, io.BytesIO(data))
    return name + ".tar.gz", result.getvalue()


def quickstart(revision, checksum):
    return f"""# Astra FS for Linux x86-64

Both Boat guests built this CLI from Git commit `{revision}`.
The executable SHA-256 is `{checksum}`.

Run these commands in the extracted directory. The demo uses temporary
files and checks both histories. A C compiler is optional.

```sh
sha256sum -c SHA256SUMS
./drift --version
sh scripts/demo.sh
```

For the coordinated build, install Python 3.11+ and a C compiler.

```sh
python3 scripts/agents_demo.py ./drift --agents 8
python3 scripts/sparse_fixture.py ./drift
python3 scripts/exploration_fixture.py ./drift --compare
```

For a private cloud workspace, follow the [gateway setup](docs/GATEWAY.md)
and [operations guide](docs/GATEWAY-OPS.md). Keep the storage credentials on
the server. The [agent client](docs/CLOUD-CLI.md) only needs Python 3.10+
and its own limited access token. A Mac can connect to the same gateway.

See the [agent workflow](docs/WORKFLOWS.md), [combined review](docs/REVIEW.md),
[Blender experiments](docs/ASSETS.md) and [optional MCP server](docs/MCP.md).
The source and notices are included. The compiler and Python dependencies are separate.
The [online report](https://github.com/mwufi/astra-fs/blob/main/docs/RESULTS.md)
contains the post-test evidence.

Keep an independent backup. A writable mount checkpoints locally on sync and
publishes on clean unmount. Follow [recovery](docs/RECOVERY.md) before retrying.
Never push a partial checkout as the whole project.
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", type=Path, help="result directory from boat-lab.py --extended")
    parser.add_argument("--out", type=Path, default=ROOT / "test-results/release")
    parser.add_argument("--agent", action="store_true", help="build the portable Python client kit")
    args = parser.parse_args()
    name, data = build(args.lab, agent=args.agent)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = args.out / name
    with tempfile.NamedTemporaryFile(dir=args.out) as temp:
        temp.write(data)
        temp.flush()
        os.link(temp.name, target)
    print(f"{digest(data)}  {target}")


if __name__ == "__main__":
    main()
