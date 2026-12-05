"""Local account profiles. Only metadata returned by public UI/CLI operations is printable."""

import base64
import binascii
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from urllib.parse import urlsplit
import webbrowser

from . import paths


class VaultError(ValueError):
    """A locally authored business error suitable for display to the user."""


class VaultTimeoutError(VaultError, TimeoutError):
    """A public timeout diagnostic for both CLI and UI callers."""


_KEEP_MARKER = object()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def masked_email(email):
    user, at, domain = _text(email).rpartition("@")
    if not (user and at and domain):
        return ""
    if len(user) >= 5:
        prefix, suffix = user[:3], user[-2:]
    elif len(user) >= 3:
        prefix, suffix = user[:2], user[-1:]
    else:
        prefix, suffix = user[:1], ""
    return f"{prefix}•••{suffix}@{domain}"


def _safe_key(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value)
            and not PureWindowsPath(value).is_reserved())


def _json_object(raw):
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        raise VaultError("文件不是有效的 UTF-8 JSON。") from None
    if not isinstance(value, dict):
        raise VaultError("文件内容必须是 JSON 对象。")
    return value


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _claims(token):
    """Claims are display hints supplied by a profile, never proof of authentication."""
    parts = _text(token).split(".")
    if len(parts) != 3 or not parts[1]:
        return {}
    body = parts[1]
    try:
        return _json_object(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, binascii.Error):
        return {}


def _auth_metadata(auth):
    tokens = auth.get("tokens") or {}
    if not isinstance(tokens, dict):
        raise VaultError("账号文件中的 tokens 结构无效。")
    access = _text(tokens.get("access_token"))
    api_key = _text(auth.get("OPENAI_API_KEY"))
    if not access and not api_key:
        raise VaultError("账号文件缺少有效的 Codex 登录凭据。")
    identity = _claims(tokens.get("id_token"))
    access_claims = _claims(access)
    auth_claim = {}
    profile_claim = {}
    for claims in (access_claims, identity):
        for name, dest in (("auth", auth_claim), ("profile", profile_claim)):
            group = claims.get("https://api.openai.com/" + name)
            if isinstance(group, dict):
                dest.update(group)
    email = (_text(identity.get("email")) or _text(profile_claim.get("email"))
             or _text(access_claims.get("email")))
    workspace = _text(auth_claim.get("chatgpt_account_id")) or _text(identity.get("chatgpt_account_id"))
    owner = (email.casefold() or _text(tokens.get("login_owner_id")) or _text(identity.get("sub"))
             or _text(access_claims.get("sub")))
    account_id = _text(tokens.get("account_id"))
    if account_id:
        key = account_id if _safe_key(account_id) else "acct-" + _digest(account_id)
    elif workspace or owner:
        key = "acct-" + _digest(json.dumps([owner, workspace], ensure_ascii=False))
    else:
        key = "acct-" + _digest(api_key or access)
    plan = (_text(auth_claim.get("chatgpt_plan_type")) or _text(identity.get("chatgpt_plan_type"))
            or _text(access_claims.get("chatgpt_plan_type")) or ("api" if api_key and not access else ""))
    workspace_name = (_text(auth_claim.get("workspace_name")) or _text(auth_claim.get("chatgpt_account_name"))
                      or _text(identity.get("workspace_name")) or _text(auth.get("workspace_name")))
    subject = (_text(tokens.get("login_owner_id")) or _text(identity.get("sub")) or _text(access_claims.get("sub")))
    member = _digest("subject:" + subject) if subject else (_digest("email:" + email.casefold()) if email else "")
    return {"account_key": key, "email": email, "plan_type": plan.lower(),
            "workspace_name": workspace_name, "_member": member}


def _public(row):
    if row is None:
        return None
    return {key: row.get(key) for key in ("account_key", "label", "email", "plan_type", "workspace_name",
                                          "added_at", "updated_at", "last_quota_snapshot")}


def _profile(key):
    if not _safe_key(key):
        raise VaultError("账号标识无效。")
    return paths.state_dir() / "profiles" / (key + ".json")


def _active_path():
    return paths.codex_home() / "auth.json"


@contextmanager
def _file_lock(name):
    directory = paths.state_dir() / ".locks"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / name).open("a+b") as handle:
        # Lock byte zero with an OS-owned lock, automatically released if the process exits.
        if os.name == "nt":
            import msvcrt
            if not handle.tell():
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            deadline = time.monotonic() + 35
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("保险箱正在被其他操作使用，等待超时。") from None
                    time.sleep(0.04)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def profile_lease(account_key):
    """Hold across a profile's RPC, including refresh write-back, or across its activation."""
    if not _safe_key(account_key):
        raise VaultError("账号标识无效。")
    return _file_lock("profile-" + _digest(account_key.casefold()) + ".lock")


def _atomic_write(path, raw, *, live_auth=False):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if live_auth:
        tmp = path.with_name(f"auth.json.pilot.{os.getpid()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            # A previous process with this PID may have crashed before replacement.
            fd, name = tempfile.mkstemp(prefix=tmp.stem + ".", suffix=".tmp", dir=path.parent)
            tmp = Path(name)
    else:
        fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
        tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        if live_auth:
            _auth_metadata(_json_object(tmp.read_bytes()))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _registry():
    try:
        accounts = _json_object((paths.state_dir() / "vault.json").read_bytes())["accounts"]
    except FileNotFoundError:
        return {}
    except KeyError:
        raise VaultError("保险箱索引缺少 accounts 字段。") from None
    if not isinstance(accounts, dict) or any(
        not _safe_key(k) or not isinstance(v, dict) or v.get("account_key") != k for k, v in accounts.items()
    ):
        raise VaultError("保险箱索引格式无效。")
    return accounts


def _save(accounts):
    _atomic_write(paths.state_dir() / "vault.json", _json_bytes({"version": 1, "accounts": accounts}))


@contextmanager
def locked_account_keys():
    """Hold a consistent on-disk view for copying the vault or purging owned files."""
    with _file_lock("vault.lock"):
        yield tuple(_registry())


def _identity(auth, accounts):
    metadata = _auth_metadata(auth)
    base = metadata["account_key"]
    # Members of the same Team can share tokens.account_id. Keep the normal workspace
    # ID for the first member and a stable workspace/member key for any later member.
    member = metadata["_member"]
    if member and (auth.get("tokens") or {}).get("account_id"):
        alternate = "acct-" + _digest(json.dumps([base, member]))
        original = accounts.get(base, {})
        other_member = original.get("_member") and original["_member"] != member
        if alternate in accounts or other_member:
            metadata["account_key"] = alternate
    return metadata


def _active_key(accounts):
    try:
        return _identity(_json_object(_active_path().read_bytes()), accounts)["account_key"]
    except FileNotFoundError:
        return None


def _upsert(accounts, raw, label=None, *, superseded_active=_KEEP_MARKER):
    identity = _identity(_json_object(raw), accounts)
    key = identity["account_key"]
    path = _profile(key)
    try:
        changed = raw != path.read_bytes()
    except FileNotFoundError:
        changed = True
    existing = accounts.get(key)
    row = dict(existing or {
        "account_key": key, "label": "", "email": "", "plan_type": "unknown", "workspace_name": "",
        "added_at": _now(), "last_quota_snapshot": None,
    })
    if changed or not existing:
        row.update({field: value for field, value in identity.items() if value})
    if label is not None:
        row["label"] = _text(label)
    if superseded_active is not _KEEP_MARKER:
        if superseded_active:
            row["_superseded_active"] = superseded_active
        else:
            row.pop("_superseded_active", None)
    if changed:
        _atomic_write(path, raw)
    if changed or row != existing:
        row["updated_at"] = _now()
        accounts[key] = row
        _save(accounts)
    return row


def _sync_current(accounts):
    try:
        raw = _active_path().read_bytes()
    except FileNotFoundError:
        return None
    key = _identity(_json_object(raw), accounts)["account_key"]
    saved = accounts.get(key)
    if saved and saved.get("_superseded_active") == hashlib.sha256(raw).hexdigest():
        # An isolated re-login replaced exactly this still-active credential.
        # The next real desktop rotation will have a different digest.
        return saved
    return _upsert(accounts, raw, superseded_active=None)


def sync_current_auth():
    with _file_lock("vault.lock"):
        return _public(_sync_current(_registry()))


def list_accounts():
    with _file_lock("vault.lock"):
        accounts = _registry()
        active = _active_key(accounts)
        return [dict(_public(row), index=i, is_current=row["account_key"] == active)
                for i, row in enumerate(accounts.values(), 1)]


def _resolve(accounts, target_key):
    target = str(target_key).strip()
    if target in accounts:
        return target
    folded = target.casefold()
    if folded == "best":
        current = _active_key(accounts)
        candidates = [row for row in accounts.values() if (row.get("last_quota_snapshot") or {}).get("score", 0) > 0]
        if not candidates:
            raise VaultError("暂无可用的额度评分，请刷新额度后再试。")
        def rank(row):
            quota = row["last_quota_snapshot"]
            return not quota.get("stale"), quota["score"], row["account_key"] == current

        return max(candidates, key=rank)["account_key"]
    if target.isascii() and target.isdigit():
        index = int(target)
        if 1 <= index <= len(accounts):
            return list(accounts)[index - 1]
        raise VaultError("账号序号超出范围。")
    exact = [key for key, row in accounts.items() if folded and folded in
             (row["label"].casefold(), row["email"].casefold(), row["email"].split("@")[0].casefold())]
    matches = exact or [key for key, row in accounts.items() if folded and row["email"].casefold().startswith(folded)]
    if len(matches) > 1:
        raise VaultError("匹配到多个账号，请使用完整账号标识或序号。")
    if not matches:
        raise VaultError("未找到指定账号。")
    return matches[0]


def _resolve_key(target_key):
    with _file_lock("vault.lock"):
        return _resolve(_registry(), target_key)


def get_profile(account_key):
    """Credential-bearing data for app-server staging; never pass the result to CLI output."""
    with _file_lock("vault.lock"):
        accounts = _registry()
        if account_key not in accounts:
            raise VaultError("账号已从保险箱移除。")
        auth = _json_object(_profile(account_key).read_bytes())
        if _identity(auth, accounts)["account_key"] != account_key:
            raise VaultError("账号快照与索引不匹配。")
        return auth


def update_rotated_profile(account_key, expected_auth, refreshed_auth, *, readonly_active=False):
    """Compare-and-swap after RPC under the caller's profile lease."""
    if expected_auth == refreshed_auth:
        return False
    with _file_lock("vault.lock"):
        accounts = _registry()
        if _identity(refreshed_auth, accounts)["account_key"] != account_key:
            raise VaultError("刷新后的凭据与原账号不匹配。")
        if account_key not in accounts or _json_object(_profile(account_key).read_bytes()) != expected_auth:
            return False
        raw = _json_bytes(refreshed_auth)
        try:
            active_raw = _active_path().read_bytes()
            active = _json_object(active_raw)
        except FileNotFoundError:
            active = None
        if active is not None and _identity(active, accounts)["account_key"] == account_key:
            if active != expected_auth:
                if accounts[account_key].get("_superseded_active") != hashlib.sha256(active_raw).hexdigest():
                    return False
            elif not readonly_active:
                _atomic_write(_active_path(), raw, live_auth=True)
        _upsert(accounts, raw)
        return True


def save_quota(account_key, snapshot, account=None):
    """Persist a normalized quota snapshot plus public account/read display metadata."""
    with _file_lock("vault.lock"):
        accounts = _registry()
        if account_key not in accounts:
            return
        row = accounts[account_key]
        account = account or {}
        for field, value in (("email", account.get("email")),
                             ("plan_type", account.get("planType") or snapshot.get("plan_type")),
                             ("workspace_name", account.get("workspaceName"))):
            if _text(value) and value != "unknown":
                row[field] = value
        row["last_quota_snapshot"] = snapshot
        row["updated_at"] = _now()
        _save(accounts)


def import_auth_file(file_path, label=None, *, from_login=False):
    raw = Path(file_path).read_bytes()
    auth = _json_object(raw)
    while True:
        with _file_lock("vault.lock"):
            key = _identity(auth, _registry())["account_key"]
        with profile_lease(key), _file_lock("vault.lock"):
            accounts = _registry()
            if key != _identity(auth, accounts)["account_key"]:
                # A concurrent import just claimed the first key for this workspace.
                continue
            if key in accounts:
                previous = _profile(key).read_bytes()
                if _refresh_time(_json_object(previous)) > _refresh_time(auth):
                    raw = previous
            existed = key in accounts
            marker = _KEEP_MARKER
            if from_login:
                try:
                    active_raw = _active_path().read_bytes()
                except FileNotFoundError:
                    active_raw = None
                if active_raw and active_raw != raw:
                    active = _json_object(active_raw)
                    if _identity(active, accounts)["account_key"] == key and active != _json_object(raw):
                        marker = hashlib.sha256(active_raw).hexdigest()
            result = _public(_upsert(accounts, raw, label, superseded_active=marker))
            if from_login:
                result["already_existed"] = existed
            return result


def _refresh_time(auth):
    try:
        stamp = datetime.fromisoformat(_text(auth.get("last_refresh")).replace("Z", "+00:00"))
        return stamp.replace(tzinfo=timezone.utc).timestamp() if stamp.tzinfo is None else stamp.timestamp()
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def set_account_label(target_key, label):
    with _file_lock("vault.lock"):
        accounts = _registry()
        row = accounts[_resolve(accounts, target_key)]
        row.update(label=_text(label), updated_at=_now())
        _save(accounts)
        return _public(row)


def remove_account(target_key):
    key = _resolve_key(target_key)
    with profile_lease(key), _file_lock("vault.lock"):
        accounts = _registry()
        if key not in accounts:
            raise VaultError("账号已从保险箱移除。")
        if key == _active_key(accounts):
            raise VaultError("该账号正由 Codex 使用，请先切换账号再移除备份。")
        row = accounts.pop(key)
        _save(accounts)
        try:
            _profile(key).unlink(missing_ok=True)
        except OSError:
            accounts[key] = row
            _save(accounts)
            raise
        return _public(row)


def switch_account(target_key, restart_desktop=False):
    # Back up the active login before even resolving an index or the optimal account.
    # Release the index lock before waiting for an in-flight query on the target.
    with _file_lock("vault.lock"):
        accounts = _registry()
        _sync_current(accounts)
        key = _resolve(accounts, target_key)
    with profile_lease(key), _file_lock("vault.lock"):
        accounts = _registry()
        current = _sync_current(accounts)
        if key not in accounts:
            raise VaultError("账号已从保险箱移除。")
        if current is None or current["account_key"] != key:
            raw = _profile(key).read_bytes()
            if _identity(_json_object(raw), accounts)["account_key"] != key:
                raise VaultError("目标快照与账号标识不匹配。")
            _atomic_write(_active_path(), raw, live_auth=True)
        row = dict(_public(accounts[key]), is_current=True)
    if restart_desktop:
        try:
            _restart_desktop()
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("账号已切换，桌面客户端重启失败，请手动重新打开 Codex。") from exc
    return row


def _restart_desktop():
    if os.name != "nt":
        raise OSError("桌面客户端重启仅适用于 Windows。")
    exe = paths.find_codex_exe()
    # Match the account SID, session, package path and executable name; send WM_CLOSE
    # through CloseMainWindow so dialogs can complete before the desktop reopens.
    script = """
    $ErrorActionPreference = 'Stop'
    $ownerSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $sessionId = (Get-Process -Id $PID).SessionId
    Get-CimInstance Win32_Process -Filter "Name='ChatGPT.exe' AND SessionId=$sessionId" | ForEach-Object {
        if ($_.ExecutablePath -like '*OpenAI.Codex*' -and
            (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $ownerSid) {
            $windowProcess = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
            if ($windowProcess -and $windowProcess.Path -like '*OpenAI.Codex*' -and $windowProcess.MainWindowHandle) {
                if (-not $windowProcess.CloseMainWindow()) { throw 'Codex close request failed' }
            }
        }
    }
    """
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                   capture_output=True, check=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    time.sleep(0.8)
    with open(os.devnull, "wb") as sink:
        subprocess.Popen([str(exe), "app"], env=dict(os.environ, CODEX_HOME=str(paths.codex_home())),
                         stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, creationflags=subprocess.CREATE_NO_WINDOW)


def _read_login_messages(pipe, inbox):
    try:
        with pipe:
            while line := pipe.readline(1024 * 1024 + 1):
                if len(line) > 1024 * 1024:
                    break
                try:
                    message = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                if isinstance(message, dict) and (
                        message.get("id") in (1, 2) or message.get("method") == "account/login/completed"):
                    inbox.put(message)
    except (OSError, ValueError):
        pass
    finally:
        inbox.put(None)


def _open_login_url(url):
    if sys.stderr is not None:
        print("请在浏览器完成官方登录，可用无痕窗口选择其他账号。", file=sys.stderr, flush=True)
        if sys.stderr.isatty():
            print(url, file=sys.stderr, flush=True)
    if not webbrowser.open(url) and not (sys.stderr and sys.stderr.isatty()):
        raise VaultError("无法打开默认浏览器，请在桌面会话或交互式终端重新登录。")


def _login_link(result):
    login_id = _text(result.get("loginId"))
    url = _text(result.get("authUrl"))
    try:
        parts = urlsplit(url)
        valid = bool(login_id and parts.scheme == "https" and parts.hostname and
                     not parts.username and not parts.password and not any(c.isspace() for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise VaultError("官方登录服务未返回有效的授权链接，请更新 Codex 后重试。")
    return login_id, url


def _wait_for_login(proc, staging, inbox, deadline, cancel_event, on_auth_url):
    from .appserver_client import _send

    _send(proc.stdin, "initialize", {"clientInfo": {"name": "codex_quota_pilot", "version": "1.0.0"}}, 1)
    waiting_for = 1
    login_id = None
    # A browser with an existing session can complete before the start response
    # is read. Keep that notification until the returned login ID is known.
    completions = {}
    while True:
        cancelled = cancel_event is not None and cancel_event.is_set()
        remaining = deadline - time.monotonic()
        if cancelled or remaining <= 0:
            if login_id:
                with suppress(OSError, ValueError):
                    _send(proc.stdin, "account/login/cancel", {"loginId": login_id}, 3)
            if cancelled:
                raise VaultError("已取消官方登录。")
            raise VaultTimeoutError("官方登录超时，请重新登录。")
        if login_id and (login_id in completions or None in completions):
            if completions.get(login_id, completions.get(None)) is False:
                raise VaultError("浏览器授权未成功，请重新发起官方登录。")
            if (staging / "auth.json").is_file():
                return
        try:
            message = inbox.get(timeout=min(0.15, remaining))
        except queue.Empty:
            continue
        if message is None:
            raise VaultError("官方登录服务已断开，未收到完整的登录结果。")
        if message.get("method") == "account/login/completed":
            params = message.get("params")
            if isinstance(params, dict) and waiting_for != 1:
                event_id = params.get("loginId")
                if (event_id is None or isinstance(event_id, str)) and (not login_id or event_id in (None, login_id)):
                    completions[event_id] = params.get("success") is not False
            continue
        if message.get("id") != waiting_for:
            continue
        result = message.get("result")
        if "error" in message or not isinstance(result, dict):
            # RPC diagnostics can contain an OAuth code, state, or credentials.
            if waiting_for == 1:
                raise VaultError("官方登录服务初始化失败，请检查 Codex 桌面版是否可用。")
            raise VaultError("官方服务无法发起浏览器授权，请稍后重试。")
        if waiting_for == 1:
            _send(proc.stdin, "initialized", {})
            _send(proc.stdin, "account/login/start", {"type": "chatgpt"}, 2)
            waiting_for = 2
        elif waiting_for == 2:
            login_id, url = _login_link(result)
            waiting_for = None
            if cancel_event is None or not cancel_event.is_set():
                try:
                    (on_auth_url or _open_login_url)(url)
                except VaultError:
                    raise
                except Exception:
                    raise VaultError("无法传递官方登录链接，请重新登录。") from None


def _stop_login_server(proc):
    with suppress(OSError):
        proc.stdin.close()
    try:
        # Give the server a chance to receive cancel and release SQLite files.
        proc.wait(timeout=0.5)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "nt" and proc.poll() is None:
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run([str(taskkill), "/F", "/T", "/PID", str(proc.pid)], timeout=2,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def _remove_login_staging(staging):
    # A scanner or final SQLite handle can briefly survive process shutdown on
    # Windows. rmtree still removes unlocked files (including auth.json).
    for delay in (0, .06, .12, .24, .48, .8):
        if delay:
            time.sleep(delay)
        with suppress(OSError):
            shutil.rmtree(staging, ignore_errors=True)
        if not staging.exists():
            break


def isolated_oauth_login(label=None, timeout_sec=180, cancel_event=None, on_auth_url=None):
    """Perform one cancellable browser login with a dedicated app-server and credential store."""
    if cancel_event is not None and cancel_event.is_set():
        raise VaultError("已取消官方登录。")
    try:
        exe = paths.find_codex_exe()
    except FileNotFoundError:
        raise VaultError("未找到 Codex 官方可执行文件，请检查桌面版安装位置。") from None

    deadline = time.monotonic() + timeout_sec
    staging = Path(tempfile.mkdtemp(prefix="codex_pilot_oauth_"))
    proc = reader = None
    try:
        (staging / "config.toml").write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")
        env = dict(os.environ, CODEX_HOME=str(staging), CODEX_SQLITE_HOME=str(staging))
        env.pop("OPENAI_API_KEY", None)
        env.pop("CODEX_API_KEY", None)
        try:
            proc = subprocess.Popen([str(exe), "app-server"], env=env, cwd=str(staging),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise VaultError("无法启动 Codex 官方登录服务，请检查桌面版安装。") from None
        inbox = queue.SimpleQueue()
        reader = threading.Thread(target=_read_login_messages, args=(proc.stdout, inbox),
                                  name="codex-oauth-stdout", daemon=True)
        reader.start()
        try:
            _wait_for_login(proc, staging, inbox, deadline, cancel_event, on_auth_url)
        except OSError as exc:
            if isinstance(exc, VaultError):
                raise
            raise VaultError("与官方登录服务通信中断，请重新登录。") from None
        sync_current_auth()
        # Check membership and import under the same vault lock, including when
        # two different login processes finish at nearly the same time.
        return import_auth_file(staging / "auth.json", label=label, from_login=True)
    except OSError as exc:
        if isinstance(exc, VaultError):
            raise
        raise VaultError("无法读写登录凭据，请检查临时目录和保险箱的访问权限。") from None
    finally:
        if proc is not None:
            with suppress(OSError, subprocess.SubprocessError):
                _stop_login_server(proc)
        if reader is not None and reader.ident is not None:
            reader.join(timeout=1)
        elif proc is not None:
            proc.stdout.close()
        _remove_login_staging(staging)
