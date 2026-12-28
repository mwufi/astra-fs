"""Offline service contract and filesystem checks. No system manager required."""

import configparser
import json
import os
import shlex
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import preflight

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def unit(name):
    # ConfigParser keeps only the last Environment= and ReadWritePaths= entries.
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    parser.read(HERE / name)
    return parser["Service"]


class ServiceTest(unittest.TestCase):
    def test_users_and_confinement(self):
        for name, user, port in (
            ("astra-gateway.service", "astra", 8787),
            ("astra-proxy.service", "astra-proxy", 8443),
        ):
            service = unit(name)
            self.assertEqual(service["User"], user)
            self.assertEqual(service["Group"], user)
            self.assertEqual(service["UMask"], "0077")
            self.assertEqual(service["ProtectSystem"], "strict")
            self.assertEqual(service["CapabilityBoundingSet"], "")
            self.assertEqual(service["NoNewPrivileges"], "yes")
            self.assertEqual(service["ProtectHome"], "yes")
            self.assertEqual(service["IPAddressDeny"], "any")
            self.assertEqual(service["IPAddressAllow"], "localhost")
            self.assertEqual(service["SocketBindDeny"], "any")
            self.assertEqual(service["SocketBindAllow"], f"ipv4:tcp:{port}")
            self.assertEqual(service["LimitCORE"], "0")
            self.assertIn("MemoryMax", service)
            self.assertIn("TasksMax", service)
            self.assertNotIn("EnvironmentFile", service)

    def test_gateway_contract(self):
        service = unit("astra-gateway.service")
        self.assertEqual(service["ReadWritePaths"], "/var/lib/astra/state /var/lib/astra/store")
        self.assertEqual(service["Environment"], f"ASTRA_STORE={preflight.LOCAL}")
        self.assertEqual(
            shlex.split(service["ExecStartPre"])[-2:],
            ["/opt/astra/deploy/gateway/preflight.py", "${ASTRA_STORE}"],
        )
        self.assertEqual(
            shlex.split(service["ExecStart"]),
            [
                "/usr/bin/env",
                "python3",
                "-B",
                "-s",
                "/opt/astra/scripts/astra_gateway.py",
                "--bin",
                "/opt/astra/drift",
                "--store",
                "${ASTRA_STORE}",
                "--auth-file",
                "/etc/astra/clients.json",
                "--state",
                "/var/lib/astra/state",
                "--listen",
                "127.0.0.1",
                "--port",
                "8787",
            ],
        )
        self.assertNotIn("ReadWritePaths", unit("astra-proxy.service"))

    def test_s3_drop_in(self):
        config = (HERE / "s3.conf").read_text()
        self.assertIn("ReadWritePaths=\nReadWritePaths=/var/lib/astra/state\n", config)
        self.assertNotIn("IPAddressDeny=", config)
        self.assertNotIn("0.0.0.0/0", config)
        self.assertIn(f"Environment=DRIFT_S3_BRIDGE={preflight.BRIDGE}\n", config)
        self.assertIn(f"Environment=PATH={preflight.S3_PATH}\n", config)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            preflight.check_sdk()

    def test_s3_role_scope(self):
        statements = json.loads((HERE / "s3-role.json").read_text())["Statement"]
        self.assertEqual(
            [row["Action"] for row in statements],
            [
                "s3:ListBucket",
                "s3:GetObject",
                "s3:PutObject",
                "s3:PutObject",
            ],
        )
        listing, read, create, advance = statements
        bucket = "arn:aws:s3:::astra-example-bucket"
        self.assertEqual(listing["Resource"], bucket)
        self.assertEqual(
            set(read["Resource"]),
            {f"{bucket}/tenant/{key}/*" for key in ("commits", "pages", "packs", "refs")},
        )
        self.assertEqual(create["Resource"], read["Resource"])
        self.assertEqual(create["Condition"], {"Null": {"s3:if-none-match": "false"}})
        self.assertEqual(advance["Resource"], f"{bucket}/tenant/refs/*")
        self.assertEqual(advance["Condition"], {"Null": {"s3:if-match": "false"}})

    def test_invalid_stores(self):
        preflight.check_store(preflight.LOCAL)
        preflight.check_store("s3://my-dedicated-bucket/tenant/project.1")
        for value in (
            "",
            "/var/lib/astra/state",
            "/other",
            "s3://bucket",
            "s3://bucket/",
            "s3://user@bucket/path",
            "s3://bucket/../other",
            "s3://bucket//other",
            "s3://bucket/path?param=1",
            "s3://astra-example-bucket/tenant",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                preflight.check_store(value)


class LayoutTest(unittest.TestCase):
    def setUp(self):
        results = ROOT / "test-results"
        results.mkdir(exist_ok=True, mode=0o700)
        workspace = tempfile.TemporaryDirectory(dir=results)
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.app = self.root / preflight.APP
        for module in preflight.MODULES:
            path = self.app / module
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        shutil.copyfile(ROOT / "scripts/astra_auth.py", self.app / "scripts/astra_auth.py")
        binary = self.app / "drift"
        binary.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00")
        binary.chmod(0o755)
        for name in ("var/lib/astra/state", "var/lib/astra/store", "etc/astra"):
            (self.root / name).mkdir(parents=True, mode=0o700)
        (self.root / "etc/astra").chmod(0o750)
        self.auth = self.root / "etc/astra/clients.json"
        self.auth.write_text('{"v":1,"clients":[]}')
        self.auth.chmod(0o400)

    def check(self, store=preflight.LOCAL, uid=None):
        preflight.check_layout(
            self.root,
            store,
            os.geteuid() if uid is None else uid,
            os.getegid(),
            owner=os.geteuid(),
        )

    def test_local_and_s3(self):
        self.check()
        (self.root / "var/lib/astra/store").rmdir()
        (self.app / "venv/bin").mkdir(parents=True)
        self.check("s3://my-dedicated-bucket/project")

    def test_private_directories_and_owner(self):
        with self.assertRaises(ValueError):
            self.check(uid=os.geteuid() + 1)
        for name in ("var/lib/astra/state", "var/lib/astra/store", "etc/astra"):
            directory = self.root / name
            directory.chmod(0o770)
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.check()
            directory.chmod(0o750 if name == "etc/astra" else 0o700)

    def test_auth_uses_real_validator(self):
        self.auth.chmod(0o600)
        with self.assertRaises(ValueError):
            self.check()
        self.auth.write_text('{"v":1,"clients":[{}]}')
        self.auth.chmod(0o400)
        with self.assertRaises(ValueError):
            self.check()

    def test_links(self):
        for path in (
            self.auth,
            self.root / "var/lib/astra/store",
            self.app / "scripts",
        ):
            real = path.with_name("real")
            path.rename(real)
            path.symlink_to(real)
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.check()
            path.unlink()
            real.rename(path)

    def test_invalid_binary_or_writable_code(self):
        binary = self.app / "drift"
        binary.chmod(0o777)
        with self.assertRaises(ValueError):
            self.check()
        binary.chmod(0o755)
        binary.write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            self.check()


if __name__ == "__main__":
    unittest.main(verbosity=2)
