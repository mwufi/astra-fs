"""Exercise offline packaging with synthetic lab data and no network or Boat call."""

import hashlib
import io
import json
import re
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import package_linux as pack

GUIDES = {
    "README.md": "docs/AGENT-KIT.md",
    "SYNC.md": "docs/SYNC.md",
    "SYNC-RECOVERY.md": "docs/SYNC-RECOVERY.md",
}


def source_archive(extra=None):
    data = io.BytesIO()
    files = {
        "package.blood": b'Package { version: "1.2.3" }',
        "LICENSE": b"example",
        "legal/BLOOD-LICENSE": b"example",
        "scripts/run": b"example script",
        "scripts/astra.py": b"client",
        "scripts/astra_video.py": b"publisher",
        "scripts/astra_sync.py": b"sync",
    }
    for path in GUIDES.values():
        files[path] = (pack.ROOT / path).read_bytes()
    if extra:
        files[extra] = b"unexpected"
    with tarfile.open(fileobj=data, mode="w") as tar:
        for path, body in files.items():
            entry = tarfile.TarInfo(path)
            entry.mode = 0o755 if path == "scripts/run" else 0o644
            entry.size = len(body)
            tar.addfile(entry, io.BytesIO(body))
    return data.getvalue()


class Package(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Path(tmp.name)
        self.archive = source_archive()
        self.binary = b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00" + bytes(64)
        (self.lab / "drift-linux-x86_64").write_bytes(self.binary)
        digest = hashlib.sha256(self.binary).hexdigest()
        self.data = {
            "revision": "a" * 40,
            "binary_sha256": digest,
            "archive_sha256": hashlib.sha256(self.archive).hexdigest(),
            "passed": True,
            "peers": [
                {
                    "peer": label,
                    "binary_sha256": digest,
                    "race_status": code,
                    "integrated": "c" * 64,
                }
                for label, code in (("a", 0), ("b", 3))
            ],
            "selfhost": {"source": "1" * 64, "candidate": "2" * 64, "published": "3" * 64},
        }
        (self.lab / "selfhost.json").write_text(json.dumps(self.data["selfhost"]))

    def package(self, **options):
        (self.lab / "summary.json").write_text(json.dumps(self.data))
        with patch.object(pack, "git", side_effect=[self.archive, b"1000000000"]):
            return pack.build(self.lab, **options)

    def test_agent_kit_only_contains_pinned_client_and_guides(self):
        name, data = self.package(agent=True)
        self.assertEqual(name, "astra-fs-1.2.3-agent.tar.gz")
        self.assertEqual((name, data), self.package(agent=True))
        root = name.removesuffix(".tar.gz") + "/"
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            expected = {
                "LICENSE",
                "REVISION",
                *GUIDES,
                "SHA256SUMS",
                "scripts/astra.py",
                "scripts/astra_video.py",
                "scripts/astra_sync.py",
            }
            self.assertEqual(set(tar.getnames()), {root + path for path in expected})
            self.assert_checksums(tar, root)
            for filename, source in GUIDES.items():
                with self.subTest(guide=filename):
                    content = tar.extractfile(root + filename).read()
                    self.assertEqual(content, (pack.ROOT / source).read_bytes())
                    links = re.findall(r"\]\(([^)]*)\)", content.decode())
                    expected_link = "SYNC.md" if filename == "SYNC-RECOVERY.md" else "SYNC-RECOVERY.md"
                    self.assertIn(expected_link, links)
                    for target in links:
                        self.assertIn(target, GUIDES)
            self.assertEqual(tar.extractfile(root + "REVISION").read(), b"a" * 40 + b"\n")
            self.assertEqual(tar.extractfile(root + "scripts/astra.py").read(), b"client")
            self.assertEqual(tar.extractfile(root + "scripts/astra_video.py").read(), b"publisher")
            self.assertEqual(tar.extractfile(root + "scripts/astra_sync.py").read(), b"sync")

    def test_archive_identity_and_checksums(self):
        name, data = self.package()
        self.assertEqual(name, "astra-fs-1.2.3-linux-x86_64.tar.gz")
        self.assertEqual((name, data), self.package())
        root = name.removesuffix(".tar.gz") + "/"
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(tar.getmember(root + "drift").mode, 0o755)
            self.assertEqual(tar.getmember(root + "scripts/run").mode, 0o755)
            self.assertEqual(tar.extractfile(root + "drift").read(), self.binary)
            self.assertEqual(tar.extractfile(root + "REVISION").read(), b"a" * 40 + b"\n")
            guide = tar.extractfile(root + "QUICKSTART.md").read()
            self.assertIn(b"https://github.com/mwufi/astra-fs/blob/main/docs/RESULTS.md", guide)
            self.assertIn(self.data["revision"].encode(), guide)
            self.assert_checksums(tar, root)

    def assert_checksums(self, tar, root):
        manifest = root + "SHA256SUMS"
        lines = tar.extractfile(manifest).read().decode().splitlines()
        expected = []
        for name in sorted(tar.getnames()):
            if name != manifest:
                sha = hashlib.sha256(tar.extractfile(name).read()).hexdigest()
                expected.append(f"{sha}  {name.removeprefix(root)}")
        self.assertEqual(lines, expected)

    def test_rejects_failed_or_mismatched_build(self):
        for field, value in (
            ("passed", False),
            ("revision", "--help"),
            ("binary_sha256", "e" * 64),
            ("archive_sha256", "f" * 64),
            ("peers", self.data["peers"][:1]),
            ("selfhost", {"published": "4" * 64}),
        ):
            with (
                self.subTest(field=field),
                patch.dict(self.data, {field: value}),
                self.assertRaises(ValueError),
            ):
                self.package()

    def test_rejects_unsafe_and_reserved_names(self):
        for name in ("../escape", "/absolute", "drift", "REVISION", "SHA256SUMS", "line\nbreak"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                pack.sources(source_archive(name))


if __name__ == "__main__":
    unittest.main(verbosity=2)
