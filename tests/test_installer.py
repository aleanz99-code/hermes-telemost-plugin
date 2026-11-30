"""Offline installer smoke tests; no real Hermes CLI or credentials."""
import os
from pathlib import Path
import pty
import select
import stat
import subprocess
import tempfile
import termios
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallerTests(unittest.TestCase):
    def setUp(self):
        sandbox = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="ym-installer-")))
        self.sandbox = sandbox
        self.hermes_home = sandbox / "Hermes profile"
        self.env_file = self.hermes_home / ".env"
        self.plugin = self.hermes_home / "plugins" / "yandex_messenger"
        self.calls = sandbox / "hermes.calls"
        bin_dir = sandbox / "bin"
        bin_dir.mkdir()
        cli = bin_dir / "hermes"
        cli.write_text(
            '#!/bin/sh\n'
            # Model the v0.22.6 override: a root home can follow active_profile;
            # a named-profile home without a flag is used as-is.
            'if [ "${1:-}" = --profile ] && [ "${2:-}" = default ]; then\n'
            '  shift 2\n'
            '  if [ "$(basename "$(dirname "$HERMES_HOME")")" = profiles ]; then\n'
            '    HERMES_HOME=$(dirname "$(dirname "$HERMES_HOME")")\n'
            '  fi\n'
            'elif [ "$(basename "$(dirname "$HERMES_HOME")")" != profiles ] && [ -f "$HERMES_HOME/active_profile" ]; then\n'
            '  HERMES_HOME="$HERMES_HOME/profiles/$(cat "$HERMES_HOME/active_profile")"\n'
            'fi\n'
            'printf "%s\\n" "$*" >> "$HERMES_CALLS"\n'
            '[ "$#" -eq 3 ] && [ "$*" = "plugins enable yandex_messenger" ] || exit 99\n'
            '[ -f "$HERMES_HOME/plugins/yandex_messenger/plugin.yaml" ] || exit 98\n'
            'exit "${ENABLE_STATUS:-0}"\n'
        )
        cli.chmod(0o700)
        self.env = {
            "PATH": f"{bin_dir}:{os.defpath}",
            "HOME": str(sandbox),
            "HERMES_HOME": str(self.hermes_home),
            "HERMES_CALLS": str(self.calls),
        }

    def install(self, *args, data=b"", enable_status=0):
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), *args], cwd=self.sandbox,
            env={**self.env, "ENABLE_STATUS": str(enable_status)},
            input=data, capture_output=True, timeout=10,
        )

    def test_enable_failure_is_not_reported_as_success(self):
        result = self.install("--no-token", enable_status=42)
        self.assertEqual(self.calls.read_text(), "plugins enable yandex_messenger\n")
        self.assertEqual(result.returncode, 42)
        self.assertIn(b"Failed to enable", result.stderr)
        self.assertNotIn(b"Installation complete", result.stdout)
        self.assertFalse(self.env_file.exists())

    def test_fresh_install_from_stdin(self):
        token = b"fake-test.token_1+-/="
        result = self.install("--token-stdin", data=token + b"\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Installation complete", result.stdout)
        self.assertNotIn(token, result.stdout + result.stderr)
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)
        self.assertEqual(self.env_file.read_bytes(), b"YANDEX_MESSENGER_TOKEN=" + token + b"\n")
        self.assertEqual(self.calls.read_text(), "plugins enable yandex_messenger\n")
        self.assertEqual((self.plugin / "adapter.py").read_bytes(),
                         (ROOT / "yandex_messenger" / "adapter.py").read_bytes())

    def test_enable_targets_install_home_despite_sticky_profile(self):
        for mode in ("unset", "custom", "named"):
            with self.subTest(mode=mode):
                root = self.sandbox / (".hermes" if mode == "unset" else mode)
                (root / "profiles" / "sticky").mkdir(parents=True)
                active = root / "active_profile"
                active.write_text("sticky\n")
                target = root / "profiles" / "selected" if mode == "named" else root
                if mode == "unset":
                    self.env.pop("HERMES_HOME", None)
                else:
                    self.env["HERMES_HOME"] = str(target)

                result = self.install("--token-stdin", data=b"fake-profile-token")

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((target / "plugins" / "yandex_messenger" / "plugin.yaml").is_file())
                self.assertTrue((target / ".env").is_file())
                self.assertEqual(active.read_text(), "sticky\n")

    def test_reinstall_replaces_env_atomically_and_keeps_other_settings(self):
        self.plugin.mkdir(parents=True)
        (self.plugin / "old.txt").write_text("previous plugin")
        unrelated = b'# comment\r\nKEEP="first\r\nYANDEX_MESSENGER_TOKEN=part-of-keep\r\nlast"\r\nKEEP_TWO=2'
        original = b"YANDEX_MESSENGER_TOKEN=old\r\n export YANDEX_MESSENGER_TOKEN = stale\r\n" + unrelated
        self.env_file.write_bytes(original)
        self.env_file.chmod(0o644)
        with self.env_file.open("rb") as previous:
            result = self.install("--token-stdin", data=b"fake-replacement")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(previous.read(), original)
            self.assertNotEqual(os.fstat(previous.fileno()).st_ino, self.env_file.stat().st_ino)
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)
        self.assertEqual(self.env_file.read_bytes(), unrelated + b"\r\nYANDEX_MESSENGER_TOKEN=fake-replacement\r\n")

    def test_reinstall_preserves_old_plugin_outside_discovery(self):
        manifest = ROOT / "yandex_messenger" / "plugin.yaml"
        self.plugin.mkdir(parents=True)
        (self.plugin / "plugin.yaml").write_bytes(manifest.read_bytes())
        (self.plugin / "old.txt").write_text("previous plugin")

        result = self.install("--no-token")

        self.assertEqual(result.returncode, 0, result.stderr)
        # Hermes scans manifests under plugins/, not just the canonical directory.
        self.assertEqual(list(self.plugin.parent.rglob("plugin.yaml")), [self.plugin / "plugin.yaml"])
        backup, = self.hermes_home.glob("yandex_messenger.bak-*")
        self.assertEqual((backup / "plugin.yaml").read_bytes(), manifest.read_bytes())
        self.assertEqual((backup / "old.txt").read_text(), "previous plugin")
        self.assertFalse((self.plugin / "old.txt").exists())

    def test_reinstall_moves_legacy_backup_outside_discovery(self):
        manifest = ROOT / "yandex_messenger" / "plugin.yaml"
        legacy = self.plugin.with_name("yandex_messenger.bak-20260101-123456-42")
        legacy.mkdir(parents=True)
        (legacy / "plugin.yaml").write_bytes(manifest.read_bytes())

        result = self.install("--no-token")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.plugin.parent.rglob("plugin.yaml")), [self.plugin / "plugin.yaml"])
        self.assertEqual((self.hermes_home / legacy.name / "plugin.yaml").read_bytes(), manifest.read_bytes())

    def test_invalid_stdin_leaves_profile_untouched(self):
        for data in (b"", b"\n", b"fake\nEXTRA=value\n", b"fake\rOTHER=value", b"fake\0suffix", b"fake # comment"):
            with self.subTest(data=data):
                result = self.install("--token-stdin", data=data)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Expected one non-empty OAuth token", result.stderr)
                self.assertFalse(self.hermes_home.exists())
                self.assertFalse(self.calls.exists())

    def test_token_arguments_are_rejected_without_echo(self):
        fake = "fake-argv-secret"
        for args in (("--token", fake), ("--token=" + fake,), (fake,), ("--token-stdin", "--no-token")):
            with self.subTest(args=args):
                result = self.install(*args)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(fake.encode(), result.stderr + result.stdout)
                self.assertFalse(self.hermes_home.exists())

    def test_noninteractive_install_requires_explicit_input_mode(self):
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"--token-stdin", result.stderr)
        self.assertFalse(self.hermes_home.exists())

    def test_interactive_prompt_disables_echo(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with subprocess.Popen(
            ["bash", str(ROOT / "install.sh")], cwd=self.sandbox, env=self.env,
            stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as proc:
            try:
                assert proc.stderr is not None
                prompt = b""
                deadline = time.monotonic() + 5
                while b"OAuth token" not in prompt:
                    if not select.select([proc.stderr], [], [], max(0, deadline - time.monotonic()))[0]:
                        self.fail("Timed out waiting for token prompt")
                    chunk = os.read(proc.stderr.fileno(), 4096)
                    self.assertTrue(chunk, prompt)
                    prompt += chunk
                self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                token = b"fake-interactive-token"
                os.write(master, token + b"\n")
                out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, prompt + err)
                self.assertNotIn(token, out + prompt + err)
                self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
                self.assertEqual(self.env_file.read_bytes(), b"YANDEX_MESSENGER_TOKEN=" + token + b"\n")
            finally:
                if proc.poll() is None:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
