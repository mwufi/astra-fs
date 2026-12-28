"""List candidate checkout paths from a pinned, read-only Blender export in an isolated worker."""

import argparse
import json
import os
import re
import sys
from pathlib import Path


def locate(root, path):
    """Only plain, in-tree files can be selected independently with checkout --only."""
    lexical = Path(os.path.normpath(path))
    if not lexical.is_relative_to(root):
        return None, "escaped"
    try:
        physical = path.resolve()
        if not physical.is_relative_to(root):
            return None, "escaped"
        if physical != lexical:
            return None, "ambiguous"
        relative = str(lexical.relative_to(root))
        if not path.exists():
            return relative, "missing"
        return relative, "present" if path.is_file() else "unsupported"
    except (OSError, RuntimeError, ValueError):
        return None, "unsupported"


def scan(root, entry, commit):
    if entry.is_absolute() or ".." in entry.parts or entry.suffix.lower() != ".blend":
        raise ValueError("expected a root-relative .blend entry")
    scene, status = locate(root, root / entry)
    if status != "present":
        raise ValueError(f"{status} scene entry")

    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.use_scripts_auto_execute = False
    result = bpy.ops.wm.open_mainfile(filepath=str(root / scene), load_ui=False, use_scripts=False)
    if result != {"FINISHED"}:
        raise RuntimeError("scene open failed")

    dependencies = []
    seen = set()
    libraries = {}
    issues = []

    def record(block, raw, kind, *, packed=False, unsupported=False):
        seen.add((block, raw))
        owner = libraries.get(block.library) if block.library else scene
        row = dict(kind=kind, name=block.name, owner=owner, raw=raw, path=None)
        if kind == "image":
            row["source"] = block.source
        if kind == "bpy":
            row["id_type"] = block.id_type
        if packed:
            status = "unsupported" if unsupported else "packed"
        elif not owner or not raw or raw.startswith("///"):
            status = "ambiguous"
        elif "\\" in raw or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
            status = "unsupported"
        elif not raw.startswith("/"):
            status = "ambiguous"
        else:
            path = Path(bpy.path.abspath(raw, library=block.library))
            row["path"], status = locate(root, path)
            if status != "escaped":
                if unsupported or any(token in raw for token in ("<UDIM>", "<UVTILE>", "#")):
                    status = "unsupported"
                elif block.is_missing:
                    status = "missing"
                elif status == "present" and (kind == "bpy" or not raw.startswith("//")):
                    # Output paths and absolute paths need operator review before relocation.
                    status = "ambiguous"
        row["status"] = status
        dependencies.append(row)
        return row

    # Blender rebases indirect library paths to the entry on load. Images still use their library.
    linked = {}
    for lib in bpy.data.libraries:
        row = record(
            lib, lib.filepath, "library", packed=bool(lib.packed_file), unsupported=lib.is_archive
        )
        linked[lib] = row
        if row["status"] == "present":
            libraries[lib] = row["path"]
    for lib, row in linked.items():
        row["linked_from"] = libraries.get(lib.parent) if lib.parent else scene
    for image in bpy.data.images:
        if image.source in ("GENERATED", "VIEWER"):
            continue
        record(
            image,
            image.filepath,
            "image",
            packed=bool(image.packed_file),
            unsupported=image.source != "FILE" or image.use_multiview,
        )

    # The default map keeps IDs alongside paths. Adding library edges here would duplicate
    # each linked library under every ID that uses it, with a different path base.
    for block, paths in bpy.data.file_path_map().items():
        for raw in paths:
            if (block, raw) not in seen:
                record(block, raw, "bpy")
    reported = set(bpy.utils.blend_paths(absolute=False, packed=False, local=False))
    for raw in sorted(reported - {raw for _, raw in seen}):
        issues.append(f"unattributed Blender path: {raw}")
    if bpy.app.autoexec_fail or any(text.use_module for text in bpy.data.texts):
        issues.append("automatic scripts disabled, check for script-dependent inputs")
    for block in bpy.data.all_ids:
        if block.is_missing:
            issues.append(f"missing {block.id_type}: {block.name_full}")

    selected = {scene}
    for row in dependencies:
        if row["status"] == "present":
            selected.add(row["path"])
    dependencies.sort(key=lambda row: (row["kind"], row["owner"] or "", row["name"], row["raw"]))
    return dict(
        schema="astra-blender-inputs-v1",
        blender=bpy.app.version_string,
        claimed_commit=commit,
        entry=scene,
        paths=sorted(selected),
        dependencies=dependencies,
        issues=sorted(issues),
        offline_verified=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("entry", type=Path, help="scene path relative to root")
    parser.add_argument("--commit", help="operator-supplied pinned commit ID (not verified)")
    args = parser.parse_args()
    if args.commit is not None and not re.fullmatch(r"[0-9a-f]{64}", args.commit):
        parser.error("expected a 64-character lowercase hex commit ID")

    # Blender writes diagnostics to native stdout, sometimes during interpreter shutdown.
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as output:
        os.dup2(2, 1)
        try:
            report = scan(args.root.resolve(strict=True), args.entry, args.commit)
        except (OSError, RuntimeError, ValueError) as exc:
            print(json.dumps(dict(error=str(exc), offline_verified=False)), file=output)
            return 1
        print(json.dumps(report, indent=2), file=output)
        if report["issues"] or any(
            row["status"] not in ("present", "packed") for row in report["dependencies"]
        ):
            return 3
        return 0


if __name__ == "__main__":
    sys.exit(main())
