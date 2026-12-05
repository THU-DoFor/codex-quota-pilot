"""Short-lived stdio connections to the official Codex desktop app-server."""

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

from . import accounts_vault as vault
from . import paths
from .models import compute_account_score, normalize_rate_limits, resets_in_human


class AppServerError(RuntimeError):
    """A public, credential-free summary of a protocol error."""


def _read_responses(pipe, inbox):
    # Only three responses concern this client. Ignore asynchronous notifications.
    try:
        while True:
            line = pipe.readline(4 * 1024 * 1024 + 1)
            if not line:
                break
            if len(line) > 4 * 1024 * 1024:
                break
            try:
                message = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if isinstance(message, dict) and message.get("id") in (1, 2, 3):
                inbox.put(message)
    except (OSError, ValueError):
        pass
    finally:
        inbox.put(None)


def _next_response(inbox, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AppServerError("官方额度服务响应超时")
    try:
        message = inbox.get(timeout=remaining)
    except queue.Empty:
        raise AppServerError("官方额度服务响应超时") from None
    if message is None:
        raise AppServerError("官方额度服务已断开连接")
    if "error" in message:
        # The server may include request headers, URLs or account information
        # in its diagnostic text. Only output a local, fixed message.
        raw_error = message["error"]
        detail = str(raw_error.get("message", "") if isinstance(raw_error, dict) else "").lower()
        if "401" in detail or "unauthorized" in detail:
            raise AppServerError("官方服务要求重新登录")
        if "429" in detail:
            raise AppServerError("官方服务请求过于频繁")
        raise AppServerError("官方服务暂未返回账号或额度数据")
    result = message.get("result")
    if not isinstance(result, dict):
        raise AppServerError("官方服务返回了无效的响应")
    return message["id"], result


def _send(pipe, method, params, request_id=None):
    # Codex's stdio transport uses the JSON-RPC message shape without a
    # jsonrpc version property, as documented by the desktop protocol.
    message = {"method": method, "params": params}
    if request_id is not None:
        message["id"] = request_id
    pipe.write((json.dumps(message) + "\n").encode("utf-8"))
    pipe.flush()


def query_app_server(codex_home, timeout_sec=12):
    """Return (account/read.result.account, account/rateLimits/read.result).

    The caller supplies a private query home. One deadline covers the handshake
    and both queries, including reordered responses and server notifications.
    """
    home = Path(codex_home).resolve()
    env = os.environ.copy()
    env.update(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home))
    # A user-level API key must not override the selected workspace's login.
    env.pop("OPENAI_API_KEY", None)
    env.pop("CODEX_API_KEY", None)
    deadline = time.monotonic() + timeout_sec
    proc = subprocess.Popen(
        [str(paths.find_codex_exe()), "app-server"], env=env, cwd=str(home),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    inbox = queue.SimpleQueue()
    reader = threading.Thread(target=_read_responses, args=(proc.stdout, inbox), daemon=True)
    reader.start()
    try:
        _send(proc.stdin, "initialize", {"clientInfo": {
            "name": "codex_quota_pilot", "version": "1.0.0"}}, 1)
        response_id, _ = _next_response(inbox, deadline)
        if response_id != 1:
            raise AppServerError("官方额度服务握手失败")
        _send(proc.stdin, "initialized", {})
        _send(proc.stdin, "account/read", {"refreshToken": False}, 2)
        _send(proc.stdin, "account/rateLimits/read", None, 3)
        responses = {}
        while len(responses) < 2:
            response_id, result = _next_response(inbox, deadline)
            if response_id in (2, 3):
                responses[response_id] = result
        account = responses[2].get("account") or {}
        rates = responses[3]
        by_id = rates.get("rateLimitsByLimitId")
        limits = rates.get("rateLimits") or (by_id.get("codex") if isinstance(by_id, dict) else None)
        if not isinstance(account, dict) or not isinstance(limits, dict) or not limits:
            raise AppServerError("官方服务暂未提供可用额度")
        return {key: account[key] for key in ("type", "email", "planType", "workspaceName")
                if isinstance(account.get(key), str)}, rates
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            reader.join(timeout=1)
            proc.stdout.close()


def _query_profile(row, timeout_sec, readonly_active):
    key = row["account_key"]
    original = vault.get_profile(key)
    with tempfile.TemporaryDirectory(prefix="codex_quota_") as folder:
        auth_path = Path(folder) / "auth.json"
        # Keep credential selection and any rotation in this profile's file
        # store even on systems configured to use a shared platform keyring.
        (auth_path.parent / "config.toml").write_text(
            'cli_auth_credentials_store = "file"\n', encoding="utf-8")
        with auth_path.open("x", encoding="utf-8") as stream:
            os.chmod(auth_path, 0o600)
            json.dump(original, stream, ensure_ascii=False)
        try:
            account, rates = query_app_server(folder, timeout_sec)
        finally:
            # The account/read request can rotate a token even if the subsequent
            # quota request encounters a timeout. Save that rotation as well.
            if auth_path.is_file():
                refreshed = json.loads(auth_path.read_text(encoding="utf-8-sig"))
                if refreshed != original:
                    vault.update_rotated_profile(key, original, refreshed, readonly_active=readonly_active)
    snapshot = normalize_rate_limits(rates)
    if not snapshot["plan_type"]:
        snapshot["plan_type"] = account.get("planType") or row.get("plan_type")
    account_id = (original.get("tokens") or {}).get("account_id")
    if account_id and snapshot["account_id"] and snapshot["account_id"] != account_id:
        raise AppServerError("官方额度所属工作区与登录快照不一致")
    snapshot["account_id"] = snapshot["account_id"] or account_id
    snapshot["score"] = compute_account_score(snapshot)
    snapshot.update(stale=False, fetched_at=int(time.time()), error=None)
    return snapshot, account


def _cached_snapshot(row, reason):
    snapshot = deepcopy(row.get("last_quota_snapshot") or normalize_rate_limits({}))
    if not snapshot.get("plan_type"):
        snapshot["plan_type"] = row.get("plan_type")
    windows = [snapshot.get("window_5h"), snapshot.get("window_7d")]
    windows.extend(snapshot.get("window_other") or [])
    for window in windows:
        if window:
            window["resets_in_human"] = resets_in_human(window.get("resets_at"))
    snapshot.setdefault("fetched_at", None)
    snapshot.update(stale=True, error=reason)
    return snapshot


def refresh_quotas(all_accounts=False, timeout_sec=12, *, readonly_active=False):
    """Probe current or all accounts and return vault rows with quota snapshots."""
    vault.sync_current_auth()
    selected = [row for row in vault.list_accounts() if all_accounts or row["is_current"]]

    def refresh(row):
        key = row["account_key"]
        with vault.profile_lease(key):
            # Re-read metadata after acquiring the lease. Another refresh may
            # already have fetched a newer snapshot or the account may be gone.
            latest = next((item for item in vault.list_accounts()
                           if item["account_key"] == key), None)
            if latest is None:
                return None
            account = None
            try:
                snapshot, account = _query_profile(latest, timeout_sec, readonly_active)
            except AppServerError as exc:
                snapshot = _cached_snapshot(latest, str(exc))
            except FileNotFoundError:
                snapshot = _cached_snapshot(latest, "找不到桌面端 Codex 或账号快照")
            except (OSError, ValueError):
                snapshot = _cached_snapshot(latest, "无法读取官方额度或账号快照")
            vault.save_quota(key, snapshot, account)
            return key

    if not selected:
        return []
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="quota") as pool:
        completed = set(pool.map(refresh, selected))
    return [row for row in vault.list_accounts() if row["account_key"] in completed]
