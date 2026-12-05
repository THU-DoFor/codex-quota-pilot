"""Per-user runtime, launchers, and cooperative lifetime of the live widget."""

import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import paths


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VBS = "Start-CodexQuotaPilot.vbs"
CMD = "codex-pilot.cmd"
SOURCE = Path(__file__).resolve().parents[1]


def _try_lock(handle):
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (OSError, BlockingIOError):
        return False


def _instance_id(handle):
    handle.seek(1)
    try:
        return uuid.UUID(hex=json.loads(handle.read(1024))["instance"]).hex
    except (ValueError, KeyError, TypeError, AttributeError):
        return None  # The owner may be between acquiring the lock and publishing.


def summon_live(state):
    """Signal the generation holding the lock. An unlocked PID file is stale."""
    try:
        handle = (state / "live.pid").open("r+b", buffering=0)
    except FileNotFoundError:
        return False
    with handle:
        deadline = time.monotonic() + 2
        while not _try_lock(handle):
            instance = _instance_id(handle)
            if instance:
                marker = state / f".summon-{instance}"
                marker.touch()
                if _instance_id(handle) == instance:
                    return True
                marker.unlink(missing_ok=True)
            if time.monotonic() >= deadline:
                raise RuntimeError("正在运行的额度顶栏尚未发布实例标识，请稍后重试")
            time.sleep(.025)
    return False


class LiveSignals:
    def __init__(self, state, instance):
        self.stop_file = state / f".stop-{instance}"
        self.summon_file = state / f".summon-{instance}"

    def __call__(self):
        return self.stop_file.exists()

    def should_summon(self):
        try:
            self.summon_file.unlink()
        except FileNotFoundError:
            return False
        return True


@contextmanager
def live_instance(summon_existing=False):
    state = paths.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    # Lock byte zero for the life of this process. Metadata starts at byte one
    # so uninstall can address this particular generation without killing a PID.
    with (state / "live.pid").open("a+b", buffering=0) as handle:
        while not _try_lock(handle):
            if not summon_existing:
                raise RuntimeError("此保险箱的额度顶栏已经运行")
            if summon_live(state):
                yield None
                return
        instance = uuid.uuid4().hex
        handle.seek(1)
        handle.truncate(1)
        handle.write(json.dumps({"pid": os.getpid(), "instance": instance}).encode("ascii"))
        signals = LiveSignals(state, instance)
        try:
            yield signals
        finally:
            handle.truncate(1)
            signals.stop_file.unlink(missing_ok=True)
            signals.summon_file.unlink(missing_ok=True)


def stop_live(state):
    lock = state / "live.pid"
    if not lock.is_file():
        return
    with lock.open("r+b", buffering=0) as handle:
        deadline = time.monotonic() + 16
        while not _try_lock(handle):
            instance = _instance_id(handle)
            if instance:
                (state / f".stop-{instance}").touch()
            if time.monotonic() >= deadline:
                raise RuntimeError("额度顶栏尚未退出，请关闭窗口后重试卸载")
            time.sleep(0.12)


def _startup_command(root):
    return f'wscript.exe "{root / VBS}"'


def _autostart(root, enable):
    if os.name != "nt":
        if enable:
            raise RuntimeError("开机自启需要 Windows")
        return False
    import winreg
    if enable:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "CodexQuotaPilot", 0, winreg.REG_SZ, _startup_command(root))
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, "CodexQuotaPilot")
        if value == _startup_command(root):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, "CodexQuotaPilot")
    except FileNotFoundError:
        pass
    return False


def _state_for(root):
    return Path(os.environ.get("CODEX_PILOT_STATE_DIR") or root / "state").resolve()


def _runtime(root):
    runtime = root / "live-runtime"
    if root == Path(root.anchor) or runtime.resolve() != runtime or runtime == paths.codex_home():
        raise ValueError("运行目录必须是独立的普通目录")
    if runtime.exists() and not (runtime / ".codex-quota-pilot").is_file():
        raise ValueError("live-runtime 中已有其他文件，请指定独立的安装目录")
    for name, encoding in ((CMD, "utf-8"), (VBS, "utf-16")):
        launcher = root / name
        if launcher.exists():
            with launcher.open(encoding=encoding) as handle:
                if "CodexQuotaPilot launcher" not in handle.read(100):
                    raise ValueError(f"目标目录中的 {name} 来自其他程序")
    return runtime


def install(autostart=False, target=None):
    from .accounts_vault import sync_current_auth

    root = paths.install_root(target)
    runtime = _runtime(root)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".install-") as tmp:
        staging = Path(tmp)
        new = staging / "runtime"
        new.mkdir()
        shutil.copy2(SOURCE / "cli.py", new)
        shutil.copy2(SOURCE / "README.md", new)
        shutil.copytree(SOURCE / "pilot_core", new / "pilot_core",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (new / ".codex-quota-pilot").write_text("1\n", encoding="ascii")
        python = Path(sys.executable).resolve()
        pythonw = python.with_name("pythonw.exe")
        interpreter = str(pythonw if pythonw.exists() else python)
        (staging / VBS).write_text(
            "' CodexQuotaPilot launcher\n" 'Option Explicit\nDim sh, root, q\nSet sh = CreateObject("WScript.Shell")\n'
            'root = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)\n'
            'q = Chr(34)\nsh.Environment("PROCESS")("CODEX_PILOT_INSTALL_ROOT") = root\n'
            f'sh.Run q & "{interpreter}" & q & " " & q & root & "\\live-runtime\\cli.py" & q & " live", 0, False\n',
            encoding="utf-16")
        (staging / CMD).write_text(
            '@echo off\n@rem CodexQuotaPilot launcher\n@chcp 65001 >nul\nsetlocal\nset "CODEX_PILOT_INSTALL_ROOT=%~dp0"\n'
            f'"{python}" "%~dp0live-runtime\\cli.py" %*\nexit /b %errorlevel%\n',
            encoding="utf-8")
        with paths.temporary_paths(CODEX_PILOT_STATE_DIR=_state_for(root)):
            current = sync_current_auth()
        # Stage everything before swapping. Keep backups through launcher and
        # registry updates so a failed reinstall restores the working release.
        installed = []
        backups = []
        try:
            for src, dst in ((new, runtime), (staging / VBS, root / VBS), (staging / CMD, root / CMD)):
                if dst.exists():
                    backup = staging / ("old-" + dst.name)
                    os.replace(dst, backup)
                    backups.append((backup, dst))
                os.replace(src, dst)
                installed.append(dst)
            if autostart:
                _autostart(root, True)
        except BaseException:
            for dst in reversed(installed):
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
            for backup, dst in reversed(backups):
                os.replace(backup, dst)
            raise
    return dict(installed=True, install_root=str(root), runtime=str(runtime),
                current_account=current, autostart_requested=autostart)


def uninstall(purge_accounts=False, target=None):
    root = paths.install_root(target)
    runtime = _runtime(root)
    state = _state_for(root)
    stop_live(state)
    _autostart(root, False)
    if runtime.exists():
        shutil.rmtree(runtime)
    for name in (CMD, VBS):
        (root / name).unlink(missing_ok=True)
    (state / "live.pid").unlink(missing_ok=True)
    if purge_accounts:
        _purge(state)
    return dict(installed=False, install_root=str(root), state_dir=str(state),
                accounts_purged=purge_accounts)


def _purge(state):
    # Only remove Pilot-owned snapshot names. An explicitly supplied state
    # directory can sit beside unrelated user files.
    vault = state / "vault.json"
    if vault.is_file():
        from .accounts_vault import locked_account_keys
        with paths.temporary_paths(CODEX_PILOT_STATE_DIR=state), locked_account_keys() as keys:
            profiles = state / "profiles"
            for key in keys:
                path = profiles / (key + ".json")
                if path.resolve().parent != profiles or profiles.resolve().parent != state:
                    raise ValueError("保险箱内的快照路径异常")
            for key in keys:
                (profiles / (key + ".json")).unlink(missing_ok=True)
            vault.unlink()
            if profiles.is_dir() and not any(profiles.iterdir()):
                profiles.rmdir()
    locks = state / ".locks"
    if locks.is_dir() and locks.resolve().parent == state:
        for path in locks.iterdir():
            if re.fullmatch(r"vault\.lock|profile-[a-f0-9]{32}\.lock", path.name):
                path.unlink(missing_ok=True)
        if not any(locks.iterdir()):
            locks.rmdir()
