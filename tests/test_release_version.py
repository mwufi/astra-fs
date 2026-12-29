"""Check the release inputs and CLI pins without building an app or a binary."""

import plistlib
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import checkout_plan as planner


class ReleaseVersion(unittest.TestCase):
    def test_mac_and_cli_match_package(self):
        spec = (ROOT / "package.blood").read_text()
        version = re.search(r'\bversion: "(\d+\.\d+\.\d+)"', spec)[1]
        toolchain = re.search(r'\btoolchain: "([^"]+)"', spec)[1]
        info = plistlib.loads((ROOT / "mac/Packaging/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleShortVersionString"], version)
        self.assertRegex(info["CFBundleVersion"], r"^[1-9][0-9]*$")

        main = (ROOT / "main.blood").read_text()
        banner = f"Astra FS {version} (drift, storage v1)"
        self.assertIn(f'Astra FS {version}  |  Blood {toolchain}  |  v1 storage', main)
        self.assertIn(f'output("{banner}")', main)
        for worktree in (False, True):
            planner.require_version(banner.encode(), worktree=worktree)

    def test_planners_keep_distinct_version_pins(self):
        older = b"Astra FS 0.7.0 (drift, storage v1)"
        planner.require_version(older)
        with self.assertRaises(planner.Invalid):
            planner.require_version(older, worktree=True)
        for worktree in (False, True):
            planner.require_version(b"Astra FS 0.7.2 (drift, storage v1)\n", worktree=worktree)
            for bad in (b"Astra FS 0.7.2 (drift, storage v2)", b"Astra FS 0.7.99 (drift, storage v1)"):
                with self.assertRaises(planner.Invalid):
                    planner.require_version(bad, worktree=worktree)


if __name__ == "__main__":
    unittest.main()
