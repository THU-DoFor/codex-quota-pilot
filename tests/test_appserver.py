"""Exercise actual subprocess pipes with an offline stand-in for the desktop CLI."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pilot_core import accounts_vault as vault
from pilot_core import appserver_client as rpc
from pilot_core.models import normalize_rate_limits


_POPEN = subprocess.Popen
_SERVER = '''
import json
import os
from pathlib import Path
import sys
import time

mode, rendezvous = sys.argv[1:]
folder = Path(os.environ["CODEX_HOME"])
assert folder == Path.cwd()
assert folder != Path(os.environ["CODEX_PILOT_CODEX_HOME"])
auth_path = folder / "auth.json"
auth = json.loads(auth_path.read_text(encoding="utf-8"))
key = auth["tokens"]["account_id"]

def receive():
    return json.loads(sys.stdin.readline())

def send(message):
    print(json.dumps(message), flush=True)

assert receive() == {"id": 1, "method": "initialize", "params": {
    "clientInfo": {"name": "codex_quota_pilot", "version": "1.0.0"}}}
send({"method": "server/notification", "params": {}})
send({"id": 1, "result": {"userAgent": "test"}})
assert receive() == {"method": "initialized", "params": {}}
assert receive() == {"id": 2, "method": "account/read", "params": {"refreshToken": False}}
assert receive() == {"id": 3, "method": "account/rateLimits/read", "params": None}
if mode == "hang":
    time.sleep(60)
if mode == "parallel":
    # Both requests must be running before either is allowed to complete.
    (Path(rendezvous) / ("arrived-" + key)).touch()
    until = time.monotonic() + 3
    while len(list(Path(rendezvous).glob("arrived-*"))) < 2:
        assert time.monotonic() < until
        time.sleep(0.02)
if mode in ("parallel", "rotate_then_error", "rotate"):
    auth["tokens"]["refresh_token"] = "rotated-" + key
    auth["last_refresh"] = "2026-01-01T00:00:00Z"
    auth_path.write_text(json.dumps(auth), encoding="utf-8")
if mode in ("rotate_then_error", "error"):
    send({"id": 3, "error": {"code": -32000, "message": "401 secret-diagnostic-payload"}})
else:
    used = 30 if key == "work" else 15
    send({"id": 3, "result": {"accountId": key, "rateLimitsByLimitId": {"codex": {
        "primary": {"usedPercent": used, "windowDurationMins": 10080},
        "planType": "pro"}}}})
    send({"method": "other/notification"})
    send({"id": 2, "result": {"account": {"email": key + "@example.test", "planType": "pro",
          "unexpectedSecret": "secret-diagnostic-payload"}}})
# Specifically exercise the parent's close, terminate, and wait sequence.
sys.stdin.read()
time.sleep(60)
'''


class AppServerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pilot_rpc_test_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "main"
        self.home.mkdir()
        self.server = self.root / "server.py"
        self.server.write_text(_SERVER, encoding="utf-8")
        env = {
            "CODEX_PILOT_STATE_DIR": str(self.root / "state"),
            "CODEX_PILOT_CODEX_HOME": str(self.home),
            "CODEX_PILOT_INSTALL_ROOT": str(self.root / "install"),
            "CODEX_PILOT_CODEX_EXE": sys.executable,
        }
        self.enterContext(patch.dict(os.environ, env))
        self.children = []
        self.query_dirs = []
        self.mode = "success"
        self.addCleanup(self.reap_children)
        self.enterContext(patch.object(rpc.subprocess, "Popen", side_effect=self.launch))

    def reap_children(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)

    def launch(self, args, **options):
        self.assertEqual(args, [str(Path(sys.executable).resolve()), "app-server"])
        self.query_dirs.append(Path(options["env"]["CODEX_HOME"]))
        process = _POPEN([sys.executable, str(self.server), self.mode, str(self.root)], **options)
        self.children.append(process)
        return process

    def write_auth(self, path, key):
        auth = {"tokens": {"account_id": key, "access_token": "fake-access-" + key,
                           "refresh_token": "old-" + key}}
        path.write_text(json.dumps(auth), encoding="utf-8")
        return path

    def assert_cleaned(self):
        for process in self.children:
            self.assertIsNotNone(process.poll())
            self.assertTrue(process.stdin.closed and process.stdout.closed)
        for folder in self.query_dirs:
            self.assertFalse(folder.exists())

    def test_out_of_order_queries_and_concurrent_profile_rotation(self):
        self.write_auth(self.home / "auth.json", "personal")
        vault.sync_current_auth()
        vault.import_auth_file(self.write_auth(self.root / "additional.json", "work"))
        self.mode = "parallel"
        rows = rpc.refresh_quotas(all_accounts=True, timeout_sec=6)
        self.assertEqual(len(rows), 2)
        self.assertNotIn("secret-diagnostic-payload", json.dumps(rows))
        self.assertNotIn("fake-access", json.dumps(rows))
        for row in rows:
            key = row["account_key"]
            self.assertEqual(row["email"], key + "@example.test")
            self.assertEqual(row["is_current"], key == "personal")
            snap = row["last_quota_snapshot"]
            self.assertFalse(snap["stale"])
            self.assertEqual(snap["window_7d"]["remaining_percent"], 70 if key == "work" else 85)
            self.assertEqual(vault.get_profile(key)["tokens"]["refresh_token"], "rotated-" + key)
        active = json.loads((self.home / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(active["tokens"]["refresh_token"], "rotated-personal")
        self.assertEqual(len(set(self.query_dirs)), 2)
        self.assert_cleaned()

    def test_failed_query_preserves_last_success_timestamp_and_saves_rotation(self):
        self.write_auth(self.home / "auth.json", "work")
        previous = rpc.refresh_quotas()[0]["last_quota_snapshot"]
        self.mode = "rotate_then_error"
        current = rpc.refresh_quotas()[0]["last_quota_snapshot"]
        self.assertTrue(current["stale"])
        self.assertIsNotNone(previous["fetched_at"])
        self.assertEqual(current["fetched_at"], previous["fetched_at"])
        self.assertEqual(current["window_7d"], previous["window_7d"])
        self.assertEqual(current["score"], previous["score"])
        self.assertNotIn("secret-diagnostic-payload", json.dumps(current))
        self.assertEqual(vault.get_profile("work")["tokens"]["refresh_token"], "rotated-work")
        self.assert_cleaned()

    def test_readonly_probe_leaves_active_auth_bytes_intact(self):
        active = self.write_auth(self.home / "auth.json", "personal")
        before = active.read_bytes()
        self.mode = "rotate"
        row = rpc.refresh_quotas(readonly_active=True)[0]
        self.assertFalse(row["last_quota_snapshot"]["stale"])
        self.assertEqual(before, active.read_bytes())
        self.assert_cleaned()

    def test_timeout_reaps_real_child_and_does_not_invent_remaining_quota(self):
        self.write_auth(self.home / "auth.json", "work")
        self.mode = "hang"
        row = rpc.refresh_quotas(timeout_sec=0.5)[0]
        snap = row["last_quota_snapshot"]
        self.assertTrue(snap["stale"])
        self.assertIn("超时", snap["error"])
        self.assertIsNone(snap["window_5h"])
        self.assertIsNone(snap["window_7d"])
        self.assertIsNone(snap["fetched_at"])
        self.assertEqual(len(self.children), 1)
        self.assert_cleaned()

    def test_only_canonical_duration_ranges_populate_named_windows(self):
        for minutes in (0, None, 239, 361, 8999, 11521, 43200):
            with self.subTest(minutes=minutes):
                snap = normalize_rate_limits({"rateLimits": {
                    "primary": {"usedPercent": 12, "windowDurationMins": minutes}}})
                self.assertIsNone(snap["window_5h"])
                self.assertIsNone(snap["window_7d"])
                self.assertEqual(snap["window_other"][0]["window_duration_mins"], minutes)
