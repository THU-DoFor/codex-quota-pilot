"""Resolve paths at call time so separate installations and test homes stay isolated."""

import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def temporary_paths(**overrides):
    """Scope CLI-only directory overrides before starting any worker threads."""
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update({key: str(value) for key, value in overrides.items()})
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def local_app_data():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")


def install_root(target=None):
    return Path(target or os.environ.get("CODEX_PILOT_INSTALL_ROOT") or
                local_app_data() / "CodexQuotaPilot").expanduser().resolve()


def state_dir():
    return Path(os.environ.get("CODEX_PILOT_STATE_DIR") or install_root() / "state").expanduser().resolve()


def codex_home():
    return Path(os.environ.get("CODEX_PILOT_CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def find_codex_exe():
    override = os.environ.get("CODEX_PILOT_CODEX_EXE")
    if override:
        exe = Path(override).expanduser().resolve()
        if exe.is_file():
            return exe
        raise FileNotFoundError("指定的 Codex 可执行文件不存在")
    candidates = (local_app_data() / "OpenAI" / "Codex" / "bin").glob("*/codex.exe")
    exe = max((p for p in candidates if p.is_file()),
              key=lambda p: (p.stat().st_mtime_ns, str(p)), default=None)
    if exe is None:
        raise FileNotFoundError("未找到 Codex 桌面版的 codex.exe")
    return exe
