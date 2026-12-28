"""Build the Mac host and embedded extension without signing or registering either one."""

import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCES = Path(__file__).resolve().parents[1]


def read(path):
    with path.open("rb") as stream:
        return plistlib.load(stream)


@unittest.skipUnless(sys.platform == "darwin", "macOS File Provider")
class Bundle(unittest.TestCase):
    def test_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "Provider"
            shutil.copytree(
                SOURCES,
                project,
                ignore=shutil.ignore_patterns("xcuserdata", "*.xcworkspace", "Tests"),
            )
            for path in ("App/WorkspaceAPI.swift", "Packaging/Icon.swift"):
                (root / path).parent.mkdir(exist_ok=True)
                shutil.copy(SOURCES.parent / path, root / path)
            subprocess.run(
                [
                    "xcrun",
                    "xcodebuild",
                    "-quiet",
                    "-project",
                    project / "AstraLocations.xcodeproj",
                    "-scheme",
                    "AstraLocations",
                    "-configuration",
                    "Release",
                    "-destination",
                    "generic/platform=macOS",
                    "-derivedDataPath",
                    root / "build",
                    "-disableAutomaticPackageResolution",
                    "CODE_SIGN_IDENTITY=",
                    "CODE_SIGNING_ALLOWED=NO",
                    "CODE_SIGNING_REQUIRED=NO",
                    "DEVELOPMENT_TEAM=",
                    "ARCHS=arm64 x86_64",
                    "ASTRA_IDENTIFIER=dev.astrafs.fixture",
                    "build",
                ],
                cwd=root,
                check=True,
                timeout=300,
            )
            app = root / "build/Build/Products/Release/Astra Locations.app/Contents"
            bundle = app / "PlugIns/AstraLocationsProvider.appex/Contents"
            group = "group.dev.astrafs.fixture"
            for directory, suffix in ((app, ""), (bundle, ".Provider")):
                info = read(directory / "Info.plist")
                self.assertEqual(
                    info["CFBundleIdentifier"], "dev.astrafs.fixture" + suffix
                )
                self.assertEqual(info["AstraAppGroup"], group)
                self.assertEqual(info["AstraKeychainGroup"], group)
                exe = directory / "MacOS" / info["CFBundleExecutable"]
                self.assertEqual(
                    set(
                        subprocess.check_output(
                            ["xcrun", "lipo", "-archs", exe]
                        ).split()
                    ),
                    {b"arm64", b"x86_64"},
                )
                self.assertFalse((directory / "embedded.provisionprofile").exists())
            self.assertTrue((app / "Resources/Astra.icns").is_file())
            extension = read(bundle / "Info.plist")["NSExtension"]
            self.assertEqual(
                extension["NSExtensionPointIdentifier"], "com.apple.fileprovider-nonui"
            )
            self.assertTrue(extension["NSExtensionFileProviderSupportsEnumeration"])
            self.assertEqual(extension["NSExtensionFileProviderDocumentGroup"], group)
            principal = extension["NSExtensionPrincipalClass"]
            for arch in ("arm64", "x86_64"):
                symbols = subprocess.check_output(
                    [
                        "xcrun",
                        "nm",
                        "-arch",
                        arch,
                        bundle / "MacOS/AstraLocationsProvider",
                    ]
                )
                self.assertIn(b"_NSExtensionMain", symbols)
                self.assertIn(b"_OBJC_CLASS_$_" + principal.encode(), symbols)
            rights = read(project / "Locations.entitlements")
            self.assertEqual(
                rights,
                {
                    "com.apple.security.app-sandbox": True,
                    "com.apple.security.network.client": True,
                    "com.apple.security.application-groups": ["$(ASTRA_GROUP)"],
                },
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
