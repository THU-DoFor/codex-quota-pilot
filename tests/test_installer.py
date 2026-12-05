"""Exercise the public CLI in a disposable home, state directory and install target."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class InstallerCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pilot_install_test_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / "安装目录 with spaces"
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = dict(os.environ, CODEX_PILOT_STATE_DIR=str(self.state),
                        CODEX_PILOT_CODEX_HOME=str(self.home),
                        CODEX_PILOT_INSTALL_ROOT=str(self.root / "env-default"),
                        LOCALAPPDATA=str(self.root / "local"), PYTHONIOENCODING="utf-8")
        self.auth = b'{"tokens":{"account_id":"local-test","access_token":"fixture-private"}}\n'
        self.config = b'model_reasoning_effort = "ultra"\r\n'
        (self.home / "auth.json").write_bytes(self.auth)
        (self.home / "config.toml").write_bytes(self.config)

    def cli(self, *args, entry=None):
        proc = subprocess.run([sys.executable, str(entry or PROJECT / "cli.py"), *map(str, args), "--json"],
                              cwd=self.root, env=self.env, capture_output=True, text=True,
                              encoding="utf-8", timeout=25)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertNotIn("fixture-private", proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def test_install_then_uninstall_preserves_accounts_and_cleans_artifacts(self):
        result = self.cli("install", "--target", self.target)
        self.assertEqual(Path(result["install_root"]), self.target)
        self.assertFalse(result["autostart_requested"])
        runtime = self.target / "live-runtime"
        for relative in ("README.md", "cli.py", "pilot_core/__init__.py", "pilot_core/ui_widget.py"):
            with self.subTest(relative=relative):
                self.assertEqual((runtime / relative).read_bytes(), (PROJECT / relative).read_bytes())
        self.assertEqual({p.name for p in (runtime / "pilot_core").glob("*.py")},
                         {p.name for p in (PROJECT / "pilot_core").glob("*.py")})
        launchers = [self.target / "codex-pilot.cmd", self.target / "Start-CodexQuotaPilot.vbs"]
        for launcher in launchers:
            self.assertTrue(launcher.is_file())
        account = self.cli("accounts", entry=runtime / "cli.py")
        self.assertEqual(account["accounts_count"], 1)
        self.assertTrue(account["accounts"][0]["is_current"])
        profile = self.state / "profiles" / "local-test.json"
        self.assertEqual(profile.read_bytes(), self.auth)
        # Removing the named installation must preserve neighboring user files.
        sentinel = self.target / "保留.txt"
        sentinel.write_bytes(b"unrelated")
        result = self.cli("uninstall", "--target", self.target)
        self.assertFalse(result["installed"])
        self.assertFalse(result["accounts_purged"])
        self.assertEqual(set(self.target.iterdir()), {sentinel})
        self.assertEqual(sentinel.read_bytes(), b"unrelated")
        self.assertEqual(profile.read_bytes(), self.auth)
        self.assertTrue((self.state / "vault.json").is_file())
        self.assertEqual((self.home / "auth.json").read_bytes(), self.auth)
        self.assertEqual((self.home / "config.toml").read_bytes(), self.config)
        self.assertFalse((self.root / "env-default").exists())

    def test_reinstall_and_explicit_purge(self):
        self.cli("install", "--target", self.target)
        self.cli("install", "--target", self.target)
        sentinel = self.state / "keep.txt"
        sentinel.write_bytes(b"private notes")
        result = self.cli("uninstall", "--target", self.target, "--purge-accounts")
        self.assertTrue(result["accounts_purged"])
        self.assertEqual(set(self.state.iterdir()), {sentinel})
        self.assertEqual((self.home / "auth.json").read_bytes(), self.auth)
