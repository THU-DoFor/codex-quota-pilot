"""Discover Codex windows and maintain the companion's HWNDs in native pixels."""

import ctypes
import os
from contextlib import contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PureWindowsPath


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    def native(cls, r):
        return cls(r.left, r.top, r.right, r.bottom)

    def intersects(self, other):
        return (self.left < other.right and other.left < self.right
                and self.top < other.bottom and other.top < self.bottom)


@dataclass(frozen=True)
class DockTarget:
    hwnd: int
    bounds: Rect
    monitor_name: str
    monitor_bounds: Rect
    occluders: tuple[Rect, ...]
    work: Rect
    dpi: int = 96


_SHELL_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "Windows.UI.Input.InputSite.WindowClass",
}
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
HWND_TOPMOST = -1
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT),
                ("flags", wt.DWORD), ("name", wt.WCHAR * 32)]


def _bind(lib, name, result, *args):
    f = getattr(lib, name)
    f.restype, f.argtypes = result, args
    return f


class _Windows:
    def __init__(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        dwm = ctypes.WinDLL("dwmapi")
        self.callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        self.enumerate = _bind(user, "EnumWindows", wt.BOOL, self.callback, wt.LPARAM)
        self.visible = _bind(user, "IsWindowVisible", wt.BOOL, wt.HWND)
        self.minimized = _bind(user, "IsIconic", wt.BOOL, wt.HWND)
        self.pid = _bind(user, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
        self.class_name = _bind(user, "GetClassNameW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
        self.layered_attributes = _bind(user, "GetLayeredWindowAttributes", wt.BOOL, wt.HWND,
                                        ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.BYTE),
                                        ctypes.POINTER(wt.DWORD))
        self.rect = _bind(user, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
        self.window_long = _bind(user, "GetWindowLongW", wt.LONG, wt.HWND, ctypes.c_int)
        self.set_window_pos = _bind(user, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
        self.attribute = _bind(dwm, "DwmGetWindowAttribute", ctypes.c_long, wt.HWND, wt.DWORD,
                               ctypes.c_void_p, wt.DWORD)
        self.monitor = _bind(user, "MonitorFromWindow", wt.HANDLE, wt.HWND, wt.DWORD)
        self.monitor_info = _bind(user, "GetMonitorInfoW", wt.BOOL, wt.HANDLE, ctypes.POINTER(_MonitorInfo))
        self.window_dpi = (_bind(user, "GetDpiForWindow", wt.UINT, wt.HWND)
                           if hasattr(user, "GetDpiForWindow") else None)
        self.thread_dpi = (_bind(user, "SetThreadDpiAwarenessContext", wt.HANDLE, wt.HANDLE)
                           if hasattr(user, "SetThreadDpiAwarenessContext") else None)
        self.open_process = _bind(kernel, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        self.close_handle = _bind(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        self.exe_path = _bind(kernel, "QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD,
                              wt.LPWSTR, ctypes.POINTER(wt.DWORD))

    def owner_pid(self, hwnd):
        pid = wt.DWORD()
        self.pid(hwnd, ctypes.byref(pid))
        return pid.value

    def process_path(self, pid):
        handle = self.open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            length = wt.DWORD(32768)
            buf = ctypes.create_unicode_buffer(length.value)
            if self.exe_path(handle, 0, buf, ctypes.byref(length)):
                return buf.value
            return ""
        finally:
            self.close_handle(handle)

    def bounds(self, hwnd):
        r = wt.RECT()
        # DWMWA_EXTENDED_FRAME_BOUNDS excludes invisible resize borders.
        if self.attribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
            if not self.rect(hwnd, ctypes.byref(r)):
                return None
        return Rect.native(r) if r.right > r.left and r.bottom > r.top else None

    @contextmanager
    def native_pixels(self):
        previous = self.thread_dpi(-3) if self.thread_dpi else None  # PER_MONITOR_AWARE
        try:
            yield
        finally:
            if previous:
                self.thread_dpi(previous)

    def below_target(self, hwnd, target_hwnd):
        # Inspect the actual stack, including our own HWND. Stop at the first
        # of the two windows; an unrelated foreground window is immaterial.
        first = None

        @self.callback
        def visit(current, _):
            nonlocal first
            if current == hwnd or current == target_hwnd:
                first = current
                return False
            return True

        self.enumerate(visit, 0)
        return first == target_hwnd

    def check_and_heal(self, hwnd, target_hwnd, expected, force):
        if self.owner_pid(hwnd) != os.getpid():
            return False
        actual = wt.RECT()
        if not self.rect(hwnd, ctypes.byref(actual)):
            raise ctypes.WinError(ctypes.get_last_error())
        drift = max(abs(actual.left - expected.left), abs(actual.top - expected.top),
                    abs(actual.right - expected.right), abs(actual.bottom - expected.bottom))
        if (not force and drift <= 3 and self.visible(hwnd)
                and self.window_long(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST
                and not (target_hwnd and self.below_target(hwnd, target_hwnd))):
            return False
        if not self.set_window_pos(hwnd, HWND_TOPMOST, expected.left, expected.top,
                                   expected.right - expected.left, expected.bottom - expected.top,
                                   SWP_NOACTIVATE | SWP_SHOWWINDOW):
            raise ctypes.WinError(ctypes.get_last_error())
        return True

    def visible_windows(self):
        """Yield ordinary desktop windows in EnumWindows' top-to-bottom Z order."""
        handles = []

        @self.callback
        def visit(hwnd, _):
            if self.visible(hwnd) and not self.minimized(hwnd):
                handles.append(hwnd)
            return True

        self.enumerate(visit, 0)
        own_pid = os.getpid()
        name = ctypes.create_unicode_buffer(256)
        for hwnd in handles:
            pid = self.owner_pid(hwnd)
            if not pid or pid == own_pid:
                continue
            if not self.class_name(hwnd, name, len(name)) or name.value in _SHELL_CLASSES:
                continue
            cloaked = wt.DWORD()
            self.attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if cloaked.value:
                continue
            alpha, flags = wt.BYTE(), wt.DWORD()
            if (self.layered_attributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags))
                    and flags.value & 2 and alpha.value == 0):  # LWA_ALPHA, fully transparent
                continue
            bounds = self.bounds(hwnd)
            if bounds is not None:
                yield hwnd, pid, bounds

    def find(self):
        windows = list(self.visible_windows())
        codex_processes = {}
        best_index, largest_area = None, 0
        for index, (hwnd, pid, bounds) in enumerate(windows):
            width, height = bounds.right - bounds.left, bounds.bottom - bounds.top
            area = width * height
            if width < 420 or height < 320 or area <= largest_area:
                continue
            if pid not in codex_processes:
                path = self.process_path(pid).casefold()
                codex_processes[pid] = ("openai.codex" in path
                                        and PureWindowsPath(path).name in {"chatgpt.exe", "codex.exe"})
            if codex_processes[pid]:
                best_index, largest_area = index, area
        if best_index is None:
            return None

        hwnd, _, bounds = windows[best_index]
        info = _MonitorInfo()
        info.size = ctypes.sizeof(info)
        if not self.monitor_info(self.monitor(hwnd, 2), ctypes.byref(info)):
            return None
        occluders = tuple(window[2] for window in windows[:best_index])
        dpi = self.window_dpi(hwnd) if self.window_dpi else 0
        return DockTarget(hwnd, bounds, info.name, Rect.native(info.monitor), occluders,
                          Rect.native(info.work), dpi or 96)


@lru_cache(maxsize=1)
def _windows():
    return _Windows()


def find_codex_window():
    if os.name != "nt":
        return None
    windows = _windows()
    # Keep rcMonitor, rcWork and GetWindowRect in the same native-pixel space
    # as DWM frame bounds, including when the caller uses a virtualized context.
    with windows.native_pixels():
        return windows.find()


def check_and_heal_window(hwnd, target_hwnd, expected_native_rect, *, force=False):
    if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM", "windows").split(":")[0] != "windows":
        return False
    windows = _windows()
    with windows.native_pixels():
        return windows.check_and_heal(hwnd, target_hwnd, expected_native_rect, force)
