import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from pilot_core import accounts_vault as vault


_POPEN = subprocess.Popen
_AUTH_URL = "https://auth.openai.com/oauth/authorize?state=fixture-browser-state"
_LOGIN_SERVER = '''
import json
import os
from pathlib import Path
import sys
import time

mode, fixture_root, url = sys.argv[1:]
fixture_root = Path(fixture_root)
home = Path(os.environ["CODEX_HOME"])
assert home.resolve() != Path(os.environ["CODEX_PILOT_CODEX_HOME"]).resolve()
assert home == Path(os.environ["CODEX_SQLITE_HOME"])
assert home.joinpath("config.toml").read_text(encoding="utf-8") == 'cli_auth_credentials_store = "file"\\n'
assert "OPENAI_API_KEY" not in os.environ and "CODEX_API_KEY" not in os.environ

def receive():
    message = json.loads(sys.stdin.readline())
    with (fixture_root / "received.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(message), file=stream)
    return message

def send(message):
    print(json.dumps(message), flush=True)

def completed(success, login_id="login-fixture"):
    send({"method": "account/login/completed", "params": {
        "loginId": login_id, "success": success,
        "error": None if success else "raw-private-server-detail"}})

def write_auth():
    (home / "auth.json").write_bytes((fixture_root / "issued.json").read_bytes())

assert receive() == {"id": 1, "method": "initialize", "params": {
    "clientInfo": {"name": "codex_quota_pilot", "version": "1.0.0"}}}
send({"id": 1, "result": {"userAgent": "test"}})
assert receive() == {"method": "initialized", "params": {}}
assert receive() == {"id": 2, "method": "account/login/start", "params": {"type": "chatgpt"}}
if mode == "start-error":
    send({"id": 2, "error": {"code": -32000, "message": "raw-private-server-detail"}})
else:
    send({"id": 2, "result": {"type": "chatgpt", "authUrl": url, "loginId": "login-fixture"}})
    if mode == "cancel":
        assert receive() == {"id": 3, "method": "account/login/cancel", "params": {"loginId": "login-fixture"}}
        send({"id": 3, "result": {"status": "canceled"}})
    elif mode == "timeout":
        pass
    elif mode == "wrong-id":
        write_auth()
        completed(True, "unrelated-login")
        time.sleep(.20)
        completed(False)
    elif mode == "completed-first":
        completed(True)
        time.sleep(.25)
        write_auth()
    else:
        write_auth()
        completed(True)
sys.stdin.read()
'''


def login(workspace, owner, email=None):
    claim = {
        "email": email or f"{owner}@example.invalid",
        "https://api.openai.com/auth": {"chatgpt_plan_type": "team", "chatgpt_account_id": workspace},
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claim).encode()).decode().rstrip("=")
    return {
        "tokens": {"access_token": "fake-access-" + owner, "refresh_token": "fake-refresh-" + owner,
                   "id_token": f"header.{encoded}.signature", "account_id": workspace, "login_owner_id": owner},
        "last_refresh": "2026-12-04T00:00:00Z", "retain_extension": {"v": 1},
    }


class VaultTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="quota_vault_test_")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.home = self.root / "codex"
        self.state = self.root / "state"
        self.home.mkdir()
        override = patch.dict(os.environ, {
            "CODEX_PILOT_STATE_DIR": str(self.state), "CODEX_PILOT_CODEX_HOME": str(self.home),
            "CODEX_PILOT_INSTALL_ROOT": str(self.root / "install"), "CODEX_HOME": str(self.home),
            "CODEX_SQLITE_HOME": str(self.home),
            "CODEX_PILOT_CODEX_EXE": str(self.root / "unavailable.exe"),
        })
        override.start()
        self.addCleanup(override.stop)
        self.active = self.home / "auth.json"
        self.config = self.home / "config.toml"
        self.sentinel = b'model_reasoning_effort = "ultra"\r\n'
        self.config.write_bytes(self.sentinel)
        self.a = login("workspace-a", "alpha")
        self.b = login("workspace-b", "beta")
        self.write(self.active, self.a)

    def tearDown(self):
        self.assertEqual(self.config.read_bytes(), self.sentinel)

    @staticmethod
    def write(path, obj):
        path.write_bytes(json.dumps(obj, indent=4).encode() + b"\r\n")
        return path

    def add(self, auth, name):
        return vault.import_auth_file(self.write(self.root / (name + ".json"), auth), name)

    def test_switch_captures_rotation_and_preserves_original_bytes(self):
        self.assertEqual(vault.sync_current_auth()["plan_type"], "team")
        self.add(self.b, "B")
        self.a["tokens"]["refresh_token"] = "fake-rotated-by-desktop"
        self.write(self.active, self.a)
        old_bytes = self.active.read_bytes()
        vault.switch_account("B")
        self.assertEqual((self.state / "profiles/workspace-a.json").read_bytes(), old_bytes)
        vault.switch_account(1)
        self.assertEqual(self.active.read_bytes(), old_bytes)
        self.assertEqual(list(self.home.glob("*.tmp")), [])
        with self.assertRaises(ValueError):
            vault.remove_account("alph")

    def test_bad_source_or_failed_replace_preserves_active_auth_and_removes_temporary_file(self):
        vault.sync_current_auth()
        self.add(self.b, "B")
        self.active.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            vault.switch_account("B")
        self.assertEqual(self.active.read_bytes(), b"{}")
        self.write(self.active, self.a)
        replace = os.replace

        def fail_for_main(source, destination):
            if destination == self.active:
                self.assertEqual(json.loads(Path(source).read_bytes()), self.b)
                raise PermissionError("temporary write failure")
            return replace(source, destination)

        with patch.object(vault.os, "replace", side_effect=fail_for_main):
            with self.assertRaises(PermissionError):
                vault.switch_account("B")
        self.assertEqual(json.loads(self.active.read_bytes()), self.a)
        self.assertEqual(list(self.home.glob("*.tmp")), [])

    def test_shared_workspace_and_multiple_workspaces_keep_distinct_profiles(self):
        vault.sync_current_auth()
        joined = login("workspace-a", "charlie")
        other_space = login("workspace-x", "alpha")
        charlie = self.add(joined, "C")
        alpha2 = self.add(other_space, "X")
        self.assertEqual(len(vault.list_accounts()), 3)
        self.assertNotEqual(charlie["account_key"], "workspace-a")
        self.assertEqual(alpha2["account_key"], "workspace-x")
        self.assertEqual(vault.get_profile(charlie["account_key"]), joined)
        with self.assertRaisesRegex(ValueError, "多个账号"):
            vault.switch_account("alpha")
        vault.switch_account("C")
        vault.remove_account("workspace-a")
        self.assertEqual(vault.sync_current_auth()["account_key"], charlie["account_key"])
        self.assertEqual(len(vault.list_accounts()), 2)

    def test_offline_fallback_identity_and_safe_filenames(self):
        first = deepcopy(self.a)
        second = login("workspace-b", "alpha")
        for auth in (first, second):
            del auth["tokens"]["account_id"]
        keys = [self.add(auth, str(i))["account_key"] for i, auth in enumerate((first, second))]
        self.assertNotEqual(*keys)
        for key in ("..\\traverse", "CON", "a:stream"):
            metadata = self.add(login(key, "delta"), "unsafe")
            self.assertRegex(metadata["account_key"], r"^acct-[a-f0-9]+$")
        api = self.add({"OPENAI_API_KEY": "fake-api-key"}, "api")
        rendered = json.dumps(vault.list_accounts()) + json.dumps(api)
        for private in ("fake-api-key", "fake-access-", "fake-refresh-", "signature", "_member"):
            self.assertNotIn(private, rendered)
        self.assertEqual(api["plan_type"], "api")

    def test_cas_and_lease_serialize_switch_with_inflight_rotation(self):
        vault.sync_current_auth()
        self.add(self.b, "B")
        fresh = deepcopy(self.b)
        fresh["tokens"]["refresh_token"] = "rotated-b"
        started = threading.Event()

        def switch_worker():
            started.set()
            return vault.switch_account("B")

        with ThreadPoolExecutor(1) as pool:
            with vault.profile_lease("workspace-b"):
                switch = pool.submit(switch_worker)
                self.assertTrue(started.wait(2))
                self.assertTrue(vault.update_rotated_profile("workspace-b", self.b, fresh))
                self.assertFalse(vault.update_rotated_profile("workspace-b", self.b, fresh))
                self.assertFalse(switch.done())
            self.assertEqual(switch.result(timeout=5)["account_key"], "workspace-b")
        self.assertEqual(json.loads(self.active.read_bytes()), fresh)
        desktop = deepcopy(fresh)
        desktop["tokens"]["refresh_token"] = "desktop-newer"
        self.write(self.active, desktop)
        stale_rpc = deepcopy(fresh)
        stale_rpc["last_refresh"] = "2026-12-05T00:00:00Z"
        self.assertFalse(vault.update_rotated_profile("workspace-b", fresh, stale_rpc))
        self.assertEqual(json.loads(self.active.read_bytes()), desktop)
        vault.switch_account("workspace-a")
        self.assertEqual(vault.get_profile("workspace-b"), desktop)

    def test_older_import_preserves_rotated_profile_while_updating_label(self):
        self.add(self.b, "B")
        outdated = deepcopy(self.b)
        outdated["last_refresh"] = "2026-11-01T00:00:00Z"
        outdated["tokens"]["refresh_token"] = "obsolete"
        renamed = self.add(outdated, "new-label")
        self.assertEqual(renamed["label"], "new-label")
        self.assertEqual(vault.get_profile(renamed["account_key"]), self.b)

    def test_multiple_processes_preserve_independent_index_updates(self):
        vault.sync_current_auth()
        worker = ("import sys; from pilot_core.accounts_vault import import_auth_file; "
                  "import_auth_file(sys.argv[1])")
        files = [self.write(self.root / f"{i}.json", login(f"space-{i}", f"owner-{i}")) for i in range(8)]
        project_root = Path(vault.__file__).resolve().parents[1]

        def do_import(file):
            proc = subprocess.run([sys.executable, "-c", worker, str(file)], cwd=project_root,
                                  capture_output=True, timeout=15, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(do_import, files))
        self.assertEqual({row["account_key"] for row in vault.list_accounts()},
                         {"workspace-a", *(f"space-{i}" for i in range(8))})

    @contextmanager
    def login_server(self, mode, *, expect_cleaned=True):
        """Use a real, offline JSON-line subprocess and observe its lifecycle."""
        self.write(self.root / "issued.json", self.b)
        executable = self.root / "mock-codex.exe"
        children = []
        homes = []
        active_before = self.active.read_bytes()

        def launch(argv, **options):
            if str(argv[0]) != str(executable):
                return _POPEN(argv, **options)  # Windows process-tree cleanup, if needed.
            self.assertEqual(argv[1:], ["app-server"])
            home = Path(options["env"]["CODEX_HOME"])
            self.assertEqual(home.parent, self.root)
            homes.append(home)
            child = _POPEN([sys.executable, "-u", "-c", _LOGIN_SERVER, mode, str(self.root), _AUTH_URL], **options)
            children.append(child)
            return child

        with patch.object(tempfile, "tempdir", str(self.root)), \
                patch.dict(os.environ, OPENAI_API_KEY="fake-key", CODEX_API_KEY="other-fake-key"), \
                patch.object(vault.paths, "find_codex_exe", return_value=executable), \
                patch.object(subprocess, "Popen", side_effect=launch):
            try:
                yield children, homes
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].poll())
                self.assertTrue(children[0].stdin.closed and children[0].stdout.closed)
                if expect_cleaned:
                    self.assertFalse(homes[0].exists())
                self.assertEqual(self.active.read_bytes(), active_before)
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=3)

    def test_oauth_new_account_and_duplicate_wait_for_both_completion_and_file(self):
        urls = []
        vault.sync_current_auth()
        for mode, existed in (("completed-first", False), ("file-first", True)):
            with self.subTest(mode=mode), self.login_server(mode):
                row = vault.isolated_oauth_login(label="备用号", timeout_sec=4, on_auth_url=urls.append)
                self.assertEqual((row["label"], row["account_key"]), ("备用号", "workspace-b"))
                self.assertIs(row["already_existed"], existed)
        self.assertEqual(urls, [_AUTH_URL, _AUTH_URL])
        self.assertEqual(vault.get_profile("workspace-b"), self.b)
        self.assertEqual(len(vault.list_accounts()), 2)

    def test_oauth_cli_opens_url_and_keeps_stdout_available_for_json(self):
        stdout, stderr = StringIO(), StringIO()
        with self.login_server("file-first"), patch("webbrowser.open", return_value=True) as browser:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                row = vault.isolated_oauth_login(timeout_sec=4)
        self.assertFalse(row["already_existed"])
        browser.assert_called_once_with(_AUTH_URL)
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(stderr.getvalue().strip())

    def test_oauth_of_current_account_survives_sync_until_desktop_rotates_again(self):
        vault.sync_current_auth()
        self.b = deepcopy(self.a)
        self.b["last_refresh"] = "2026-12-05T00:00:00Z"
        self.b["tokens"]["refresh_token"] = "fresh-official-login"
        with self.login_server("file-first"):
            row = vault.isolated_oauth_login(timeout_sec=4, on_auth_url=lambda _: None)
        self.assertTrue(row["already_existed"])
        key = self.a["tokens"]["account_id"]
        self.assertEqual(vault.sync_current_auth()["account_key"], key)
        self.assertEqual(vault.get_profile(key), self.b)
        self.a["tokens"]["refresh_token"] = "desktop-rotated-later"
        self.a["last_refresh"] = "2026-12-06T00:00:00Z"
        self.write(self.active, self.a)
        vault.sync_current_auth()
        self.assertEqual(vault.get_profile(key), self.a)

    def test_oauth_cancel_event_sends_matching_request_and_imports_nothing(self):
        cancel = threading.Event()
        def cancel_after_link(url):
            self.assertEqual(url, _AUTH_URL)
            cancel.set()
        with self.login_server("cancel"), self.assertRaisesRegex(vault.VaultError, "^已取消官方登录。$"):
            vault.isolated_oauth_login(timeout_sec=4, cancel_event=cancel, on_auth_url=cancel_after_link)
        messages = [json.loads(line) for line in (self.root / "received.jsonl").read_text().splitlines()]
        self.assertEqual(messages[-1], {"id": 3, "method": "account/login/cancel",
                                        "params": {"loginId": "login-fixture"}})
        self.assertNotIn("workspace-b", {row["account_key"] for row in vault.list_accounts()})

    def test_oauth_timeout_is_visible_and_reaps_appserver(self):
        urls = []
        with self.login_server("timeout"), self.assertRaisesRegex(vault.VaultError, "超时"):
            vault.isolated_oauth_login(timeout_sec=1.5, on_auth_url=urls.append)
        self.assertEqual(urls, [_AUTH_URL])
        self.assertNotIn("workspace-b", {row["account_key"] for row in vault.list_accounts()})

    def test_oauth_ignores_other_login_and_redacts_failure_details(self):
        for mode in ("wrong-id", "start-error"):
            with self.subTest(mode=mode), self.login_server(mode), self.assertRaises(vault.VaultError) as error:
                vault.isolated_oauth_login(timeout_sec=4, on_auth_url=lambda _: None)
            self.assertNotIn("raw-private-server-detail", str(error.exception))
            self.assertNotIn("workspace-b", {row["account_key"] for row in vault.list_accounts()})

    def test_oauth_locked_staging_cleanup_retries_after_process_exit(self):
        remove_tree = shutil.rmtree
        tries = []
        with self.login_server("file-first") as (children, homes):
            def locked_once(path, *args, **kwargs):
                if Path(path) in homes:
                    self.assertIsNotNone(children[0].poll(), "cleanup started before app-server exited")
                    tries.append(path)
                    if len(tries) == 1:
                        if kwargs.get("ignore_errors"):
                            return
                        raise PermissionError("[WinError 32] logs_2.sqlite")
                return remove_tree(path, *args, **kwargs)
            with patch.object(shutil, "rmtree", side_effect=locked_once):
                row = vault.isolated_oauth_login(timeout_sec=4, on_auth_url=lambda _: None)
            self.assertEqual(row["account_key"], "workspace-b")
            self.assertGreaterEqual(len(tries), 2)

    def test_oauth_persistent_cleanup_lock_preserves_import_success(self):
        with self.login_server("file-first", expect_cleaned=False):
            def locked(path, *args, **kwargs):
                if not kwargs.get("ignore_errors"):
                    raise PermissionError("[WinError 32] logs_2.sqlite")
            with patch.object(shutil, "rmtree", side_effect=locked):
                row = vault.isolated_oauth_login(timeout_sec=4, on_auth_url=lambda _: None)
        self.assertEqual(vault.get_profile(row["account_key"]), self.b)
