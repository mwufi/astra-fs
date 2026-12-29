"""Add bounded, in-memory timestamps to a throwaway copy of the 88d1e43 writer."""

import argparse
from pathlib import Path

# Each name denotes elapsed time since the previous probe in that request.
WRITE = ("metadata", "stage")
SYNC = ("marker_header", "checksum", "lock_validate", "append", "tip", "stable", "finalize")
STAMP = "l.profile.push_u64_le(std.sys.Clock.now())"


def replace(body, old, new):
    if body.count(old) != 1:
        raise ValueError(f"expected exactly one {old!r} in the pinned helper")
    return body.replace(old, new)


def instrument(original, target):
    target.mkdir(mode=0o700)
    (target / "package.blood").write_bytes((original / "package.blood").read_bytes())
    main = (original / "main.blood").read_text()
    main = replace(main, "std.sys.Stdio,std.os.Libc}", "std.sys.Stdio,std.os.Libc,std.sys.Clock}")
    main = replace(main, "let known = l.files", "if write { " + STAMP + " }\n        let known = l.files")
    main = replace(
        main,
        "if write { reply(l.stage(id,st,start,data))?; continue }",
        """if write {
            %s
            let status = l.stage(id,st,start,data)
            %s
            reply(status)?
            continue
        }"""
        % (STAMP, STAMP),
    )
    main = replace(
        main,
        "if stop { return }",
        """if stop {
                for i in 0..(l.profile.len()/8) {
                    let stamp = std.bytes.load_u64_le(l.profile.view_of(),i*8)
                    std.sys.Stdio.eprintln("MARK $stamp")
                }
                return
            }""",
    )
    (target / "main.blood").write_text(main)

    body = (original / "layer.blood").read_text()
    body = replace(
        body,
        "pub struct Layer {",
        "pub struct Layer {\n    profile: std.bytes.Bytes = std.bytes.Bytes.with_capacity(65536)",
    )
    before, sync = body.split("pub fn Layer.sync(")
    sync, after = sync.split("pub fn Layer.replay(")
    sync = replace(sync, "std.sys.Fs,std.os.Libc }", "std.sys.Fs,std.os.Libc,std.sys.Clock }")
    sync = replace(sync, "if l.marker", "if l.pending > 0 { " + STAMP + " }\n    if l.marker")
    for anchor in (
        "let seal = std.crypto",
        "l.bytes.push_bytes(seal)",
        "if std.sys.Fs.write_at(fd, l.end",
        "if std.sys.Fs.write_at(fd, 8",
        "std.sys.Fs.sync(fd",
        "let committed = std.sys.Fs.stat_fd",
    ):
        sync = replace(sync, anchor, STAMP + "\n    " + anchor)
    sync = replace(sync, "l.pending = 0", "l.pending = 0\n    " + STAMP)
    (target / "layer.blood").write_text(
        before + "pub fn Layer.sync(" + sync + "pub fn Layer.replay(" + after
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("original", type=Path)
    p.add_argument("target", type=Path)
    args = p.parse_args()
    instrument(args.original, args.target)
