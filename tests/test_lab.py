"""Exercise Boat controller budgets and failure cleanup with no network or VM launches."""

import hashlib
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "boat_lab", Path(__file__).resolve().parents[1] / "scripts/boat-lab.py"
)
lab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lab)


class Controller(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        with patch.object(lab, "ROOT", Path(root.name)):
            self.job = lab.Lab("0" * 40)

    def test_untrusted_arguments_never_form_shell_commands(self):
        self.assertEqual(lab.guest_id("bx_one-2"), "bx_one-2")
        for invalid in ("", "user", "bx_foo bar", "bx_foo;id", "bx_foo\n", "--help"):
            with self.assertRaises(ValueError):
                lab.guest_id(invalid)

    def test_deadline_prevents_guest_action(self):
        self.job.deadline = 0
        with patch.object(subprocess, "Popen") as launch:
            with self.assertRaises(TimeoutError):
                self.job.call("ssh", "bx_first", "true")
            launch.assert_not_called()

    def test_interrupted_second_launch_stops_both_matched_guests(self):
        ids = ["bx_first", "bx_second"]
        with (
            patch.object(self.job, "call", side_effect=[b"", TimeoutError]) as create,
            patch.object(self.job, "find_owned", side_effect=[ids[:1], ids]),
            patch.object(subprocess, "run") as stop,
        ):
            with self.assertRaises(TimeoutError):
                self.job.launch(2)
            for call in create.call_args_list:
                args = call.args
                self.assertEqual(args[0], "new")
                self.assertIn("--no-env", args)
                self.assertIn("--no-snapshots", args)
                self.assertEqual(args[args.index("--ttl") + 1], "3600")
                self.assertIn("astra-run=" + self.job.run, args)
            self.job.stop_owned()
            self.assertEqual(
                [c.args[0][-2:] for c in stop.call_args_list], [["stop", vm] for vm in ids]
            )

    def test_stop_failure_does_not_abandon_other_guests(self):
        self.job.owned = ["bx_first", "bx_second"]
        with (
            patch.object(self.job, "find_owned", side_effect=ValueError),
            patch.object(subprocess, "run", side_effect=[OSError, None, OSError]) as stop,
        ):
            with self.assertRaisesRegex(RuntimeError, "bx_first"):
                self.job.stop_owned()
            self.assertEqual(
                [c.args[0][-1] for c in stop.call_args_list], ["bx_first", "bx_second", "bx_first"]
            )

    def test_retained_binary_must_match_the_two_guests(self):
        data = b"ELF fixture"

        def transfer(*args, **kwargs):
            args[-1].write_bytes(data)

        with patch.object(self.job, "call", side_effect=transfer):
            with self.assertRaises(RuntimeError):
                self.job.retain_binary("bx_a", "b" * 64)
            self.job.retain_binary("bx_a", hashlib.sha256(data).hexdigest())
            dest = self.job.output / "drift-linux-x86_64"
            self.assertEqual(dest.read_bytes(), data)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)

    def test_result_keeps_delayed_diagnostics_out_of_machine_output(self):
        work = self.job.output / "guest"
        (work / "test-results").mkdir(parents=True)

        def local_shell(vm, script, log=None, **options):
            p = subprocess.run(
                ["bash", "-euc", script], cwd=work, capture_output=True, check=True
            )
            if log:
                (self.job.output / log).write_bytes(p.stdout + p.stderr)
                return None
            return p.stdout

        with patch.object(self.job, "shell", side_effect=local_shell):
            pin = "a" * 64
            script = f"echo {pin}; echo verified >&2"
            result = self.job.result("bx_a", script, log="selfhost-accept.log", timeout=1)
            self.assertEqual(result, pin)
            log = (self.job.output / "selfhost-accept.log").read_text()
            self.assertEqual(log.splitlines()[-1], pin)
            self.assertIn("verified", log)
            with self.assertRaises(subprocess.CalledProcessError):
                self.job.result("bx_a", f"echo {pin}; false", log="peer-a.log", timeout=1)
            with self.assertRaises(ValueError):
                self.job.result("bx_a", script, log="../escape.log", timeout=1)

    def test_selfhost_pins_controls_and_rejects_inconsistent_peer(self):
        ids = ["1" * 64, "2" * 64, "3" * 64, "3" * 64]
        guests = ["bx_a", "bx_b"]

        with patch.object(self.job, "result", side_effect=ids) as shell:
            report = self.job.selfhost(guests, "")
            self.assertEqual(list(report.values()), ids[:3])
            self.assertEqual([c.args[0] for c in shell.call_args_list], guests * 2)
            self.assertTrue(shell.call_args_list[2].args[1].endswith(ids[0] + " " + ids[1]))
            shell.side_effect = ids[:3] + ["4" * 64]
            with self.assertRaisesRegex(RuntimeError, "different self-host"):
                self.job.selfhost(guests, "")
            for invalid in ("", "unrecognized result", ids[0] + "\n" + ids[1]):
                shell.side_effect = [invalid]
                with self.assertRaisesRegex(RuntimeError, "expected exactly one commit ID"):
                    self.job.selfhost(guests, "")

    def test_storage_check_requires_private_tunnel_and_generated_credentials(self):
        # Stub timeout in the guest's synthetic setup. No SDK or network calls.
        self.job.envfile = "./lab.env"
        setup = self.job.output / "lab.env"
        invoked = self.job.output / "invoked"
        dest = self.job.output / "storage-check.json"
        config = """
            export AWS_ACCESS_KEY_ID=astra-lab AWS_SECRET_ACCESS_KEY=$(printf "%048d" 1)
            export AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
            export AWS_EC2_METADATA_DISABLED=true NO_PROXY=127.0.0.1
            export AWS_ENDPOINT_URL_S3=http://127.0.0.1:51001
            timeout() {
                echo "$*" > invoked
                [[ -z ${AWS_PROFILE:-} && -z ${AWS_SESSION_TOKEN:-} ]] || return 2
                echo '{"ok":true,"step":"complete"}'
                return 0
            }
        """

        def guest(vm, script, *, log, timeout):
            self.assertEqual((vm, log), ("bx_b", "storage-check.log"))
            return subprocess.run(
                ["/bin/bash", "-euc", script],
                cwd=self.job.output,
                capture_output=True,
                check=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "AWS_PROFILE": "unused",
                    "AWS_SESSION_TOKEN": "unused",
                },
                timeout=timeout,
            ).stdout.strip()

        with patch.object(self.job, "result", side_effect=guest):
            for invalid in (
                config.replace("51001", "51002"),
                config.replace("AWS_ENDPOINT_URL_S3", "OTHER_ENDPOINT"),
                config.replace("astra-lab", "other"),
                config.replace("%048d", "%047d"),
                config.replace("METADATA_DISABLED=true", "METADATA_DISABLED=false"),
                config.replace("CONFIG_FILE=/dev/null", "CONFIG_FILE=unused"),
            ):
                setup.write_text(invalid)
                with self.assertRaises(subprocess.CalledProcessError):
                    self.job.storage_check("bx_b", 51001)
                self.assertFalse(invoked.exists())
            setup.write_text(config.replace('"complete"', '"byte_range"'))
            with self.assertRaisesRegex(RuntimeError, "incomplete S3 preflight"):
                self.job.storage_check("bx_b", 51001)
            setup.write_text(config.replace("true,", "false,").replace("return 0", "return 1"))
            with self.assertRaises(subprocess.CalledProcessError) as failed:
                self.job.storage_check("bx_b", 51001)
            self.assertIn('"ok":false', failed.exception.stderr)
            self.assertFalse(dest.exists())
            setup.write_text(config)
            self.job.storage_check("bx_b", 51001)
            self.assertEqual(dest.read_text(), '{"ok":true,"step":"complete"}\n')
            self.assertEqual(
                invoked.read_text().strip(),
                "-k 5s 90s .venv/bin/python3 -I -B scripts/astra_storage_check.py "
                f"--s3-scratch s3://astra-lab/preflight/{self.job.run} --write-scratch",
            )

    def test_compare_pins_race_result_rescue_and_integration(self):
        common = dict(
            base="0" * 64,
            binary_sha256="1" * 64,
            winning_commit="2" * 64,
            main="3" * 64,
            rescue="4" * 64,
            integrated="5" * 64,
            winner="b",
        )
        a = dict(common, peer="a", race_status=3)
        b = dict(common, peer="b", race_status=0)
        lab.check_peers([a, b])
        for key, value in [
            ("binary_sha256", "a" * 64),
            ("race_status", 3),
            ("winner", "a"),
            ("rescue", "b" * 64),
            ("integrated", "bad"),
        ]:
            with self.assertRaises(RuntimeError, msg=key):
                lab.check_peers([a, dict(b, **{key: value})])


if __name__ == "__main__":
    unittest.main(verbosity=2)
