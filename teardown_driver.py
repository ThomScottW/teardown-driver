"""Background Teardown runner, D3D12 spectator stream, and zero-focus input bridge."""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import io
import json
import math
import os
import queue
import re
import signal
import sys
import tempfile
import threading
import time
import winreg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from PIL import Image

if sys.platform != "win32":
    raise SystemExit("teardown-driver only runs on Windows.")

# ---------------------------------------------------------------------------
# Win32 bindings
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def _bind(dll: ctypes.WinDLL, specs: list[tuple[str, list[Any], Any]]) -> None:
    for name, argtypes, restype in specs:
        fn = getattr(dll, name)
        fn.argtypes = argtypes
        fn.restype = restype


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_bind(user32, [
    ("EnumWindows", [WNDENUMPROC, wt.LPARAM], wt.BOOL),
    ("GetWindowThreadProcessId", [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
    ("GetClientRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    ("GetWindow", [wt.HWND, wt.UINT], wt.HWND),
    ("IsWindow", [wt.HWND], wt.BOOL),
    ("IsWindowVisible", [wt.HWND], wt.BOOL),
    ("GetDC", [wt.HWND], wt.HDC),
    ("ReleaseDC", [wt.HWND, wt.HDC], ctypes.c_int),
    ("PrintWindow", [wt.HWND, wt.HDC, wt.UINT], wt.BOOL),
    ("PostMessageW", [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
    ("MapVirtualKeyW", [wt.UINT, wt.UINT], wt.UINT),
    ("CreateDesktopW", [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p], wt.HANDLE),
    ("CloseDesktop", [wt.HANDLE], wt.BOOL),
    ("SetThreadDesktop", [wt.HANDLE], wt.BOOL),
    ("SetProcessDPIAware", [], wt.BOOL),
])
_bind(gdi32, [
    ("CreateCompatibleDC", [wt.HDC], wt.HDC),
    ("CreateCompatibleBitmap", [wt.HDC, ctypes.c_int, ctypes.c_int], wt.HBITMAP),
    ("SelectObject", [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ),
    ("GetDIBits", [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT], ctypes.c_int),
    ("DeleteObject", [wt.HGDIOBJ], wt.BOOL),
    ("DeleteDC", [wt.HDC], wt.BOOL),
])
_bind(kernel32, [
    ("CreateProcessW", [
        wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD,
        ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION),
    ], wt.BOOL),
    ("CreateJobObjectW", [ctypes.c_void_p, wt.LPCWSTR], wt.HANDLE),
    ("SetInformationJobObject", [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD], wt.BOOL),
    ("AssignProcessToJobObject", [wt.HANDLE, wt.HANDLE], wt.BOOL),
    ("ResumeThread", [wt.HANDLE], wt.DWORD),
    ("WaitForSingleObject", [wt.HANDLE, wt.DWORD], wt.DWORD),
    ("GetExitCodeProcess", [wt.HANDLE, ctypes.POINTER(wt.DWORD)], wt.BOOL),
    ("TerminateProcess", [wt.HANDLE, wt.UINT], wt.BOOL),
    ("CloseHandle", [wt.HANDLE], wt.BOOL),
])

try:
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
except Exception:
    user32.SetProcessDPIAware()

# Win32 constants
STILL_ACTIVE = 259
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
DESKTOP_ALL_ACCESS = 0x000F01FF
GW_OWNER = 4
PW_CLIENT_RENDER = 3  # PW_CLIENTONLY | PW_RENDERFULLCONTENT

WM_CLOSE = 0x0010
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_MOUSEMOVE = 0x0200
MOUSE_BTNS = {
    "left": (0x0201, 0x0202, 0x0001),    # WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON
    "right": (0x0204, 0x0205, 0x0002),   # WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON
    "middle": (0x0207, 0x0208, 0x0010),  # WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON
}
MOUSE_KEYS = {"LMB": "left", "RMB": "right", "MMB": "middle"}

VK_MAP: dict[str, int] = {
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{chr(c): c for c in range(ord("0"), ord("9") + 1)},
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
    "BACKSPACE": 0x08, "TAB": 0x09, "ENTER": 0x0D, "RETURN": 0x0D,
    "SHIFT": 0x10, "CTRL": 0x11, "ALT": 0x12, "ESC": 0x1B, "ESCAPE": 0x1B,
    "SPACE": 0x20, "PAGEUP": 0x21, "PAGEDOWN": 0x22, "END": 0x23, "HOME": 0x24,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    "INSERT": 0x2D, "DELETE": 0x2E,
}
EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}
MAX_SEQ_STEPS = 32
MAX_SEQ_MS = 30000
MAX_SEQ_SHOTS = 8
CTRL_CHAR_VKS = {"\n": 0x0D, "\t": 0x09, "\b": 0x08}
STEP_OPS = {"shot", "wait", "move", "text", "down", "up", "click", "key", "keys"}

DEFAULT_ARENA_XML = """<scene version="3" shadowVolume="200 100 200">
\t<environment template="sunny" skyboxrot="-35" sunBrightness="4.2" fogParams="400 2000 1 20"/>
\t<water pos="0 -2 0" size="4000 4000" depth="20" wave="0.25" ripple="0.25" foam="0.4" color="0.02 0.08 0.16" visibility="3"/>
\t<voxbox name="ground" tags="unbreakable" pos="-60 -2 -60" size="1200 20 1200" material="masonry" color="0.34 0.35 0.37" texture="6 0.22"/>
\t<spawnpoint pos="0 0.5 0" rot="0 0 0"/>
\t<body name="target_wall" dynamic="true">
\t\t<voxbox pos="-6 0 14" size="120 40 10" material="brick" color="0.65 0.28 0.22"/>
\t</body>
\t<body name="crates" dynamic="true">
\t\t<voxbox pos="3 0 9" size="16 16 16" material="wood" color="0.62 0.45 0.26"/>
\t</body>
\t<script file="main.lua"/>
\t<script file="sandbox.lua" param0="weather=false"/>
</scene>
"""


# ---------------------------------------------------------------------------
# Steam / Teardown discovery
# ---------------------------------------------------------------------------
def find_teardown_dir() -> Path | None:
    if env_dir := os.environ.get("TEARDOWN_DIR"):
        p = Path(env_dir)
        if (p / "teardown_modtest.exe").is_file():
            return p

    steam_roots: list[Path] = []
    for hive, subkey, val in [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
    ]:
        try:
            with winreg.OpenKey(hive, subkey) as k:
                steam_roots.append(Path(winreg.QueryValueEx(k, val)[0]))
        except OSError:
            pass

    libraries: list[Path] = []
    for root in steam_roots:
        libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            text = vdf.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                libraries.append(Path(m.group(1).replace("\\\\", "\\")))

    for lib in dict.fromkeys(libraries):
        cand = lib / "steamapps" / "common" / "Teardown"
        if (cand / "teardown_modtest.exe").is_file():
            return cand
    return None


def _build_env_block(env: dict[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    block = "".join(f"{k}={v}\0" for k, v in items) + "\0"
    return ctypes.create_unicode_buffer(block)


def _quote_cmdline(args: list[str]) -> str:
    return " ".join(f'"{a}"' if (" " in a or a == "") else a for a in args)


# ---------------------------------------------------------------------------
# Managed background Teardown process + desktop-bound capture & input worker
# ---------------------------------------------------------------------------
class TeardownDriver:
    def __init__(
        self,
        teardown_dir: Path,
        map_path: str,
        mod_id: str,
        layers: str,
        script: str,
        logfile: Path,
        desktop_name: str | None,
        target_fps: float,
        max_width: int,
        jpeg_quality: int,
    ) -> None:
        self.teardown_dir = teardown_dir
        self.map_path = map_path
        self.mod_id = mod_id
        self.layers = layers
        self.script = script
        self.logfile = logfile
        self.desktop_name = desktop_name
        self.target_fps = max(1.0, min(60.0, target_fps))
        self.max_width = max(320, max_width)
        self.jpeg_quality = max(30, min(95, jpeg_quality))

        self.cond = threading.Condition()
        self.stop_event = threading.Event()
        self.abort_event = threading.Event()
        self._actions_lock = threading.Lock()
        self._closed = False
        self.actions: queue.Queue[tuple[dict[str, Any], threading.Event, dict[str, Any]]] = queue.Queue()

        self.hdesk: int = 0
        self.hjob: int = 0
        self.hproc: int = 0
        self.pid: int = 0
        self.alive: bool = False
        self.exit_code: int | None = None
        self.hwnd: int = 0
        self.size: tuple[int, int] = (0, 0)
        self.latest_jpeg: bytes = b""
        self.seq: int = 0
        self._shot_seq: int = 0
        self.fps: float = 0.0
        self.stream_clients: int = 0
        self.last_demand: float = 0.0
        self.last_capture: float = 0.0

        self._held_keys: set[int] = set()
        self._held_buttons: set[str] = set()
        self._cursor_xy: tuple[int, int] | None = None
        self._worker: threading.Thread | None = None
        self._fps_frames: int = 0
        self._fps_t0: float = 0.0

        # Cached GDI objects (owned exclusively by worker thread)
        self._gdi_key: tuple[int, int, int] = (0, 0, 0)
        self._mem_dc: int = 0
        self._bmp: int = 0
        self._old_bmp: int = 0
        self._buf: ctypes.Array[ctypes.c_char] | None = None

    def start(self) -> None:
        try:
            if self.desktop_name:
                self.hdesk = user32.CreateDesktopW(self.desktop_name, None, None, 0, DESKTOP_ALL_ACCESS, None)
                if not self.hdesk:
                    raise OSError(f"CreateDesktopW({self.desktop_name!r}) failed (err={ctypes.get_last_error()})")

            self.hjob = kernel32.CreateJobObjectW(None, None)
            if not self.hjob:
                raise OSError(f"CreateJobObjectW failed (err={ctypes.get_last_error()})")
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                self.hjob, JOB_OBJECT_EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise OSError(f"SetInformationJobObject failed (err={ctypes.get_last_error()})")

            try:
                self.logfile.unlink(missing_ok=True)
            except OSError:
                pass

            exe = self.teardown_dir / "teardown_modtest.exe"
            cmd = [
                str(exe), "-windowed", "-quarter_screen",
                "-logfile", str(self.logfile),
                "-mod_test_host", self.mod_id, self.map_path, self.layers, self.script,
            ]
            env = os.environ.copy()
            env["SteamAppId"] = "1167630"
            env["SteamGameId"] = "1167630"
            env_block = _build_env_block(env)

            si = _STARTUPINFOW()
            si.cb = ctypes.sizeof(_STARTUPINFOW)
            if self.desktop_name:
                si.lpDesktop = f"WinSta0\\{self.desktop_name}"
            pi = _PROCESS_INFORMATION()

            cmdline = ctypes.create_unicode_buffer(_quote_cmdline(cmd))
            ok = kernel32.CreateProcessW(
                str(exe), cmdline, None, None, False,
                CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT,
                ctypes.byref(env_block), str(self.teardown_dir),
                ctypes.byref(si), ctypes.byref(pi),
            )
            if not ok:
                raise OSError(f"CreateProcessW failed (err={ctypes.get_last_error()})")

            self.hproc = pi.hProcess
            self.pid = pi.dwProcessId
            try:
                if not kernel32.AssignProcessToJobObject(self.hjob, self.hproc):
                    raise OSError(f"AssignProcessToJobObject failed (err={ctypes.get_last_error()})")
                kernel32.ResumeThread(pi.hThread)
            finally:
                kernel32.CloseHandle(pi.hThread)

            self.alive = True
            self._worker = threading.Thread(target=self._worker_main, name="td-desktop-worker", daemon=True)
            self._worker.start()
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=3.0)
        if self.hproc:
            if self._poll_alive():
                kernel32.TerminateProcess(self.hproc, 0)
                kernel32.WaitForSingleObject(self.hproc, 3000)
            kernel32.CloseHandle(self.hproc)
            self.hproc = 0
        if self.hjob:
            kernel32.CloseHandle(self.hjob)
            self.hjob = 0
        if self.hdesk:
            user32.CloseDesktop(self.hdesk)
            self.hdesk = 0

    def status(self) -> dict[str, Any]:
        with self.cond:
            return {
                "alive": self.alive,
                "pid": self.pid,
                "hwnd": self.hwnd,
                "ready": bool(self.alive and self.hwnd and self.seq > 0),
                "size": list(self.size),
                "seq": self.seq,
                "fps": round(self.fps, 1),
                "exit_code": self.exit_code,
                "desktop": self.desktop_name or "current",
            }

    def get_snapshot(self, timeout: float = 2.0, fresh: bool = False) -> tuple[bytes, int]:
        with self.cond:
            if not self.alive:
                return b"", 0
            now = time.monotonic()
            self.last_demand = now
            stale = fresh or (now - self.last_capture) > 0.35
            if self.latest_jpeg and not stale:
                return self.latest_jpeg, self.seq
            prev_seq = self.seq
            deadline = now + timeout
            while self.alive and not self.stop_event.is_set():
                if self.latest_jpeg and (not stale or self.seq > prev_seq):
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.cond.wait(timeout=rem)
            return self.latest_jpeg, self.seq

    def read_log(
        self,
        since: int | None = None,
        lines: int | None = None,
        grep: str | None = None,
        max_bytes: int = 16384,
    ) -> tuple[int, str]:
        try:
            with open(self.logfile, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                if since is not None:
                    start = 0 if since < 0 or since > size else since
                    if size - start > max_bytes:
                        start = size - max_bytes
                else:
                    start = max(0, size - max(max_bytes, 65536))
                f.seek(start)
                raw = f.read(size - start)
        except OSError:
            return 0, ""
        text = raw.decode("utf-8", errors="replace")
        if grep:
            try:
                pat = re.compile(grep, re.IGNORECASE)
                text = "\n".join(ln for ln in text.splitlines() if pat.search(ln))
            except re.error as exc:
                return size, f"(invalid grep regex: {exc})"
        if lines is not None:
            text = "\n".join(text.splitlines()[-max(1, min(400, lines)):])
        if len(text.encode("utf-8")) > max_bytes:
            text = text.encode("utf-8")[-max_bytes:].decode("utf-8", errors="ignore")
        return size, text

    def dispatch_action(self, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if timeout is None:
            timeout = min(MAX_SEQ_MS / 1000.0 + 6.0, 40.0)
        done = threading.Event()
        result: dict[str, Any] = {}
        with self._actions_lock:
            if self._closed or not self.alive:
                return {"ok": False, "error": "driver stopped", "_status": 503}
            if payload.get("release"):
                self.abort_event.set()
                while True:
                    try:
                        _, q_done, q_res = self.actions.get_nowait()
                    except queue.Empty:
                        break
                    q_res.update({"ok": False, "error": "aborted by release", "_status": 499})
                    q_done.set()
            self.actions.put((payload, done, result))
        if not done.wait(timeout=timeout):
            return {"ok": False, "error": "action timed out"}
        return result

    # --- Worker thread internals (all USER/GDI calls happen strictly on this thread) ---
    def _poll_alive(self) -> bool:
        if not self.hproc:
            return False
        code = wt.DWORD()
        if not kernel32.GetExitCodeProcess(self.hproc, ctypes.byref(code)):
            return False
        if code.value == STILL_ACTIVE:
            return True
        self.exit_code = int(code.value)
        return False

    def _free_gdi(self) -> None:
        if self._mem_dc and self._old_bmp:
            gdi32.SelectObject(self._mem_dc, self._old_bmp)
            self._old_bmp = 0
        if self._bmp:
            gdi32.DeleteObject(self._bmp)
            self._bmp = 0
        if self._mem_dc:
            gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = 0
        self._gdi_key = (0, 0, 0)
        self._buf = None

    def _valid_hwnd(self, hwnd: int) -> bool:
        if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return False
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value == self.pid

    def _find_main_window(self) -> tuple[int, int, int] | None:
        best: tuple[int, int, int, int] | None = None  # (area, hwnd, cw, ch)

        def cb(hwnd: int, _lp: int) -> bool:
            nonlocal best
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == self.pid and user32.IsWindowVisible(hwnd):
                if user32.GetWindow(hwnd, GW_OWNER):
                    return True
                rc = wt.RECT()
                if user32.GetClientRect(hwnd, ctypes.byref(rc)):
                    w, h = rc.right - rc.left, rc.bottom - rc.top
                    if w > 200 and h > 200 and (best is None or w * h > best[0]):
                        best = (w * h, hwnd, w, h)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return (best[1], best[2], best[3]) if best else None

    def _capture_frame(self, hwnd: int, w: int, h: int, max_width: int | None = None) -> bytes | None:
        hwnd_dc = user32.GetDC(hwnd)
        if not hwnd_dc:
            return None
        try:
            if self._gdi_key != (hwnd, w, h):
                self._free_gdi()
                mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
                bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h) if mem_dc else 0
                if not mem_dc or not bmp:
                    if bmp:
                        gdi32.DeleteObject(bmp)
                    if mem_dc:
                        gdi32.DeleteDC(mem_dc)
                    return None
                old_bmp = gdi32.SelectObject(mem_dc, bmp)
                self._mem_dc, self._bmp, self._old_bmp = mem_dc, bmp, old_bmp
                self._gdi_key = (hwnd, w, h)
                self._buf = ctypes.create_string_buffer(w * h * 4)

            if not user32.PrintWindow(hwnd, self._mem_dc, PW_CLIENT_RENDER):
                return None

            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            if not gdi32.GetDIBits(self._mem_dc, self._bmp, 0, h, self._buf, ctypes.byref(bmi), 0):
                return None

            img = Image.frombuffer("RGB", (w, h), self._buf, "raw", "BGRX", 0, 1)
            cap_w = self.max_width if max_width is None else max(320, min(w, int(max_width)))
            if w > cap_w:
                nh = max(1, int(round(h * (cap_w / w))))
                img = img.resize((cap_w, nh), Image.Resampling.BILINEAR)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=self.jpeg_quality)
            return out.getvalue()
        finally:
            user32.ReleaseDC(hwnd, hwnd_dc)

    def _tick(self, force: bool = False, width: int | None = None) -> tuple[bytes | None, int]:
        hwnd = self.hwnd
        if not self._valid_hwnd(hwnd):
            win = self._find_main_window()
            with self.cond:
                self.hwnd = win[0] if win else 0
                self.size = (win[1], win[2]) if win else (0, 0)
            hwnd = self.hwnd
        else:
            rc = wt.RECT()
            if user32.GetClientRect(hwnd, ctypes.byref(rc)):
                w, h = rc.right - rc.left, rc.bottom - rc.top
                if w > 0 and h > 0:
                    with self.cond:
                        self.size = (w, h)

        with self.cond:
            want = force or self.seq == 0 or self.stream_clients > 0 or (time.monotonic() - self.last_demand < 3.0)
            w, h = self.size
        if not (hwnd and w > 0 and h > 0 and want):
            return None, self.seq

        try:
            jpg = self._capture_frame(hwnd, w, h, max_width=width)
        except Exception:
            jpg = None
        if not jpg:
            return None, self.seq

        self._fps_frames += 1
        now = time.monotonic()
        fps_val = None
        if now - self._fps_t0 >= 1.0:
            fps_val = self._fps_frames / (now - self._fps_t0)
            self._fps_frames = 0
            self._fps_t0 = now
        with self.cond:
            if width is None or not self.latest_jpeg:
                self.latest_jpeg = jpg
                self.seq += 1
                self.last_capture = now
                if fps_val is not None:
                    self.fps = fps_val
                self.cond.notify_all()
                return jpg, self.seq
            self._shot_seq += 1
            return jpg, self._shot_seq

    def _pump(self, ms: int) -> None:
        deadline = time.monotonic() + (ms / 1000.0)
        interval = 1.0 / self.target_fps
        while not self.stop_event.is_set() and not self.abort_event.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            t0 = time.monotonic()
            if self.stream_clients > 0 or (t0 - self.last_demand < 3.0):
                self._tick()
            step = min(rem, max(0.005, interval - (time.monotonic() - t0)))
            if self.stop_event.wait(step):
                break

    def _mk_flags(self) -> int:
        flags = 0
        for btn in self._held_buttons:
            flags |= MOUSE_BTNS[btn][2]
        if 0x10 in self._held_keys:
            flags |= 0x0004  # MK_SHIFT
        if 0x11 in self._held_keys:
            flags |= 0x0008  # MK_CONTROL
        return flags

    def _post_key(self, hwnd: int, vk: int, down: bool) -> None:
        sc = user32.MapVirtualKeyW(vk, 0)
        ext = (1 << 24) if vk in EXTENDED_VKS else 0
        if down:
            lp = ext | (sc << 16) | 1
            user32.PostMessageW(hwnd, WM_KEYDOWN, vk, lp)
            self._held_keys.add(vk)
        else:
            lp = (1 << 31) | (1 << 30) | ext | (sc << 16) | 1
            user32.PostMessageW(hwnd, WM_KEYUP, vk, lp)
            self._held_keys.discard(vk)

    def _client_xy(self, hwnd: int, x: Any, y: Any) -> tuple[int, int] | None:
        rc = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
            return None
        cw, ch = max(1, rc.right - rc.left), max(1, rc.bottom - rc.top)
        default_x, default_y = self._cursor_xy if self._cursor_xy else (cw // 2, ch // 2)
        if isinstance(x, bool) or isinstance(y, bool):
            return None
        px = default_x if x is None else (int(round(x * cw)) if 0.0 <= float(x) <= 1.0 else int(x))
        py = default_y if y is None else (int(round(y * ch)) if 0.0 <= float(y) <= 1.0 else int(y))
        return max(0, min(cw - 1, px)), max(0, min(ch - 1, py))

    def _post_button(self, hwnd: int, btn: str, down: bool, xy: tuple[int, int] | None = None) -> None:
        dn_msg, up_msg, _ = MOUSE_BTNS[btn]
        pos = xy or self._cursor_xy or self._client_xy(hwnd, None, None) or (0, 0)
        self._cursor_xy = pos
        lp = ((pos[1] & 0xFFFF) << 16) | (pos[0] & 0xFFFF)
        if down:
            user32.PostMessageW(hwnd, WM_MOUSEMOVE, self._mk_flags(), lp)
            self._held_buttons.add(btn)
            user32.PostMessageW(hwnd, dn_msg, self._mk_flags(), lp)
        else:
            self._held_buttons.discard(btn)
            user32.PostMessageW(hwnd, up_msg, self._mk_flags(), lp)

    def _post_tok(self, hwnd: int, tok: tuple[str, Any], down: bool, xy: tuple[int, int] | None = None) -> None:
        kind, val = tok
        if kind == "key":
            self._post_key(hwnd, val, down)
        else:
            self._post_button(hwnd, val, down, xy)

    def _release_all(self, hwnd: int) -> None:
        if not self._valid_hwnd(hwnd):
            self._held_keys.clear()
            self._held_buttons.clear()
            return
        for vk in list(self._held_keys):
            self._post_key(hwnd, vk, False)
        for btn in list(self._held_buttons):
            self._post_button(hwnd, btn, False)

    def _parse_input_name(self, raw: Any) -> tuple[str, Any] | None:
        name = str(raw).strip().upper()
        if name in MOUSE_KEYS:
            return ("mouse", MOUSE_KEYS[name])
        if name in VK_MAP:
            return ("key", VK_MAP[name])
        return None

    @staticmethod
    def _parse_coord(val: Any) -> float | None:
        if val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            raise ValueError("invalid coordinate")
        return float(val)

    @staticmethod
    def _parse_hold_ms(raw: Any) -> int:
        if isinstance(raw, bool):
            raise ValueError("invalid ms")
        return max(34, min(5000, int(raw)))

    def _validate_steps(self, steps: list[Any]) -> tuple[list[dict[str, Any]], str | None]:
        if len(steps) > MAX_SEQ_STEPS:
            return [], f"too many steps (max {MAX_SEQ_STEPS})"
        parsed: list[dict[str, Any]] = []
        total_ms = 0
        shots = 0
        for idx, st in enumerate(steps):
            if not isinstance(st, dict):
                return [], f"step {idx} must be an object"
            ops = STEP_OPS.intersection(st.keys())
            if len(ops) != 1:
                return [], f"step {idx}: specify exactly one action key ({sorted(ops) or 'none'})"
            op_key = next(iter(ops))
            if op_key == "shot":
                if not st["shot"]:
                    return [], f"step {idx}: shot must be truthy"
                shots += 1
                if shots > MAX_SEQ_SHOTS:
                    return [], f"too many shots (max {MAX_SEQ_SHOTS})"
                parsed.append({"op": "shot"})
            elif op_key == "wait":
                try:
                    if isinstance(st["wait"], bool):
                        raise ValueError()
                    ms = max(0, min(15000, int(st["wait"])))
                except (TypeError, ValueError):
                    return [], f"step {idx}: invalid wait ms"
                total_ms += ms
                parsed.append({"op": "wait", "ms": ms})
            elif op_key == "move":
                mv = st["move"]
                if not isinstance(mv, list) or len(mv) != 2:
                    return [], f"step {idx}: move must be [x, y]"
                try:
                    x, y = self._parse_coord(mv[0]), self._parse_coord(mv[1])
                    if x is None or y is None:
                        raise ValueError()
                except ValueError:
                    return [], f"step {idx}: invalid move coords"
                parsed.append({"op": "move", "x": x, "y": y})
            elif op_key == "text":
                if not isinstance(st["text"], str):
                    return [], f"step {idx}: text must be a string"
                txt = st["text"].replace("\r\n", "\n").replace("\r", "\n")
                if len(txt) > 256:
                    return [], f"step {idx}: text too long (max 256)"
                total_ms += sum(34 if ch in CTRL_CHAR_VKS else 20 for ch in txt)
                parsed.append({"op": "text", "text": txt})
            elif op_key in ("down", "up"):
                tok = self._parse_input_name(st[op_key])
                if tok is None:
                    return [], f"step {idx}: unknown key"
                try:
                    x, y = self._parse_coord(st.get("x")), self._parse_coord(st.get("y"))
                except ValueError:
                    return [], f"step {idx}: invalid x/y"
                parsed.append({"op": op_key, "tok": tok, "x": x, "y": y})
            elif op_key == "click":
                btn = str(st["click"]).lower()
                if btn not in MOUSE_BTNS:
                    return [], f"step {idx}: unsupported button {btn!r}"
                try:
                    ms = self._parse_hold_ms(st.get("ms", 80))
                    x, y = self._parse_coord(st.get("x")), self._parse_coord(st.get("y"))
                except (TypeError, ValueError):
                    return [], f"step {idx}: invalid ms or x/y"
                total_ms += ms
                parsed.append({"op": "hold", "toks": [("mouse", btn)], "ms": ms, "x": x, "y": y})
            else:  # key / keys
                raw_keys = st["keys"] if op_key == "keys" else [st["key"]]
                if not isinstance(raw_keys, list) or not raw_keys:
                    return [], f"step {idx}: empty keys"
                toks = []
                for item in raw_keys:
                    tok = self._parse_input_name(item)
                    if tok is None:
                        return [], f"step {idx}: unknown key {item!r}"
                    toks.append(tok)
                try:
                    ms = self._parse_hold_ms(st.get("ms", 80))
                    x, y = self._parse_coord(st.get("x")), self._parse_coord(st.get("y"))
                except (TypeError, ValueError):
                    return [], f"step {idx}: invalid ms or x/y"
                total_ms += ms
                parsed.append({"op": "hold", "toks": toks, "ms": ms, "x": x, "y": y})
            if total_ms > MAX_SEQ_MS:
                return [], f"sequence exceeds max duration ({MAX_SEQ_MS}ms)"
        return parsed, None

    def _exec_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        hwnd = self.hwnd
        if payload.get("release"):
            self.abort_event.clear()
            self._release_all(hwnd)
            if not self.alive or not self._valid_hwnd(hwnd):
                return {"ok": False, "error": "game window not ready", "_status": 503}
            return {"ok": True, "released": True}

        if not self.alive or not self._valid_hwnd(hwnd):
            return {"ok": False, "error": "game window not ready", "_status": 503}

        raw_steps = payload.get("steps") if "steps" in payload else [payload]
        if not isinstance(raw_steps, list):
            return {"ok": False, "error": "'steps' must be a list"}
        steps, err = self._validate_steps(raw_steps)
        if err:
            return {"ok": False, "error": err}

        width = payload.get("width")
        if width is not None:
            try:
                if isinstance(width, bool):
                    raise ValueError()
                width = max(320, min(4096, int(width)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid width"}

        self.abort_event.clear()
        has_input = any(s["op"] in ("hold", "down", "up", "move", "text") for s in steps)
        if has_input:
            user32.PostMessageW(hwnd, WM_ACTIVATE, 1, 0)
            user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)

        frames: list[bytes] = []
        seqs: list[int] = []
        has_shot = any(s["op"] == "shot" for s in steps)
        try:
            for st in steps:
                if self.stop_event.is_set() or self.abort_event.is_set():
                    break
                op = st["op"]
                if op == "wait":
                    self._pump(st["ms"])
                elif op == "shot":
                    jpg, seq = self._tick(force=True, width=width)
                    if jpg:
                        frames.append(jpg)
                        seqs.append(seq)
                elif op == "move":
                    xy = self._client_xy(hwnd, st["x"], st["y"])
                    if xy is None:
                        return {"ok": False, "error": "GetClientRect failed"}
                    self._cursor_xy = xy
                    user32.PostMessageW(hwnd, WM_MOUSEMOVE, self._mk_flags(), ((xy[1] & 0xFFFF) << 16) | (xy[0] & 0xFFFF))
                elif op == "text":
                    for ch in st["text"]:
                        if self.stop_event.is_set() or self.abort_event.is_set():
                            break
                        if ch in CTRL_CHAR_VKS:
                            vk = CTRL_CHAR_VKS[ch]
                            self._post_key(hwnd, vk, True)
                            self._pump(34)
                            self._post_key(hwnd, vk, False)
                        elif 0x20 <= ord(ch) <= 0xFFFF:
                            user32.PostMessageW(hwnd, WM_CHAR, ord(ch), 1)
                            self._pump(20)
                elif op in ("down", "up"):
                    xy = self._client_xy(hwnd, st["x"], st["y"]) if (st["x"] is not None or st["y"] is not None) else None
                    self._post_tok(hwnd, st["tok"], op == "down", xy)
                elif op == "hold":
                    xy = self._client_xy(hwnd, st["x"], st["y"]) if (st["x"] is not None or st["y"] is not None) else None
                    for tok in st["toks"]:
                        self._post_tok(hwnd, tok, True, xy)
                    self._pump(st["ms"])
                    for tok in reversed(st["toks"]):
                        self._post_tok(hwnd, tok, False, xy)
        finally:
            self._release_all(hwnd)

        if payload.get("auto_shot") and not has_shot and not self.stop_event.is_set():
            if has_input:
                self._pump(100)
            jpg, seq = self._tick(force=True, width=width)
            if jpg:
                frames.append(jpg)
                seqs.append(seq)

        return {"ok": True, "steps": len(steps), "seqs": seqs, "frames": frames}

    def _worker_main(self) -> None:
        frame_interval = 1.0 / self.target_fps
        self._fps_frames = 0
        self._fps_t0 = time.monotonic()

        try:
            if self.hdesk and not user32.SetThreadDesktop(self.hdesk):
                print(f"[teardown-driver] SetThreadDesktop failed (err={ctypes.get_last_error()})", file=sys.stderr, flush=True)
                self.stop_event.set()
                return

            while not self.stop_event.is_set():
                t0 = time.monotonic()
                if not self._poll_alive():
                    if self.exit_code == 53:
                        print("[teardown-driver] ERROR: exited with code 53 (is Steam running?)", file=sys.stderr, flush=True)
                    break

                # Drain queued input actions on this desktop-bound thread
                while True:
                    try:
                        payload, done, result = self.actions.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        result.update(self._exec_action(payload))
                    except Exception as exc:
                        result.update({"ok": False, "error": str(exc)})
                    finally:
                        done.set()

                self._tick()
                sleep_s = max(0.005, frame_interval - (time.monotonic() - t0))
                self.stop_event.wait(sleep_s)
        finally:
            with self._actions_lock:
                self._closed = True
                while True:
                    try:
                        _, done, result = self.actions.get_nowait()
                    except queue.Empty:
                        break
                    result.update({"ok": False, "error": "driver stopped", "_status": 503})
                    done.set()
            if self.hwnd:
                self._release_all(self.hwnd)
                if self.stop_event.is_set() and self._valid_hwnd(self.hwnd):
                    user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            self._free_gdi()
            with self.cond:
                self.alive = False
                self.hwnd = 0
                self.cond.notify_all()


# ---------------------------------------------------------------------------
# HTTP spectator & control server
# ---------------------------------------------------------------------------
INDEX_HTML = b"""<!doctype html>
<html>
<head>
<meta charset="utf-8"/>
<title>teardown-driver</title>
<style>
  html,body{margin:0;width:100%;height:100%;background:#0b0c10;overflow:hidden;font-family:system-ui,sans-serif;color:#e6e6e6}
  .wrap{display:flex;align-items:center;justify-content:center;width:100%;height:100%}
  img{max-width:100%;max-height:100%;object-fit:contain;display:none}
  .hud{position:fixed;top:10px;left:12px;background:rgba(0,0,0,.68);padding:6px 11px;border-radius:6px;font-size:12px;border:1px solid rgba(255,255,255,.12)}
  .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;background:#e0a800}
  .live .dot{background:#2ecc71}.off .dot{background:#e74c3c}
</style>
</head>
<body>
  <div id="hud" class="hud"><span class="dot"></span><span id="txt">Connecting...</span></div>
  <div class="wrap"><img id="v" alt="Teardown Live Stream"/></div>
<script>
const img=document.getElementById('v'), hud=document.getElementById('hud'), txt=document.getElementById('txt');
let streaming=false, lastPid=0;
function attach(pid){streaming=true;lastPid=pid;img.style.display='block';img.src='/stream.mjpg?t='+Date.now();}
img.onerror=()=>{streaming=false;setTimeout(()=>{if(!streaming)poll();},1000);};
async function poll(){
  try{
    const r=await fetch('/status',{cache:'no-store'});
    const s=await r.json();
    if(s.ready){
      hud.className='hud live';
      txt.textContent=`LIVE | ${s.fps} fps | ${s.size[0]}x${s.size[1]} | ${s.desktop}`;
      if(!streaming || s.pid!==lastPid)attach(s.pid);
    }else if(s.alive){
      hud.className='hud'; txt.textContent='Booting Teardown...'; streaming=false;
    }else if(s.exit_code===null){
      hud.className='hud'; txt.textContent='Idle (waiting for first tool call)'; streaming=false;
    }else{
      hud.className='hud off'; txt.textContent=`Offline (exit=${s.exit_code})`; streaming=false;
    }
  }catch{
    hud.className='hud off'; txt.textContent='Disconnected - retrying...'; streaming=false;
  }
}
poll(); setInterval(poll,1500);
</script>
</body>
</html>
"""


class DriverSession:
    """Owns the active TeardownDriver instance with lazy start and restart support."""

    def __init__(self, td_dir: Path, args: argparse.Namespace) -> None:
        self.td_dir = td_dir
        self.args = args
        self._lock = threading.Lock()
        self.driver: TeardownDriver | None = None
        self._cfg = {
            "map_arg": args.map,
            "mod_id": args.mod_id,
            "layers": args.layers,
            "script": args.script,
        }

    def _default_arena_path(self) -> str:
        sibling = Path(__file__).resolve().parent / "arena.xml"
        if sibling.is_file():
            return str(sibling)
        tmp = Path(tempfile.gettempdir()) / "teardown_driver_arena.xml"
        tmp.write_text(DEFAULT_ARENA_XML, encoding="utf-8")
        return str(tmp)

    def _build(
        self,
        map_arg: str | None = None,
        mod_id: str | None = None,
        layers: str | None = None,
        script: str | None = None,
    ) -> tuple[TeardownDriver, dict[str, str]]:
        raw_map = self._cfg["map_arg"] if map_arg is None else map_arg
        new_mod = mod_id if mod_id is not None else ("" if map_arg is not None else self._cfg["mod_id"])
        new_layers = self._cfg["layers"] if layers is None else layers
        new_script = self._cfg["script"] if script is None else script

        if raw_map:
            map_p = Path(raw_map)
            if not map_p.is_file() and not (self.td_dir / raw_map).is_file():
                raise FileNotFoundError(f"Map file not found: {raw_map}")
            map_str = str(map_p.resolve()) if map_p.is_file() else raw_map
            auto_mod = f"local-{map_p.resolve().parent.name.replace('_', '-')}" if map_p.is_file() else "builtin"
            resolved_mod = new_mod or auto_mod
        else:
            map_str = self._default_arena_path()
            resolved_mod = new_mod or "builtin"

        logfile = self.args.logfile or (Path(tempfile.gettempdir()) / f"teardown_driver_{self.args.port}_{os.getpid()}.log")
        desktop = None if self.args.visible else self.args.desktop
        drv = TeardownDriver(
            teardown_dir=self.td_dir,
            map_path=map_str,
            mod_id=resolved_mod,
            layers=new_layers,
            script=new_script,
            logfile=logfile,
            desktop_name=desktop,
            target_fps=self.args.fps,
            max_width=self.args.width,
            jpeg_quality=self.args.quality,
        )
        return drv, {"map_arg": raw_map, "mod_id": new_mod, "layers": new_layers, "script": new_script}

    def _wait_ready(self, drv: TeardownDriver, timeout: float = 35.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = drv.status()
            if st["ready"]:
                return
            if not st["alive"]:
                raise RuntimeError(f"Teardown exited during startup (exit_code={st['exit_code']})")
            time.sleep(0.25)
        raise TimeoutError("Timed out waiting for Teardown window to become ready")

    def ensure_started(self, wait_ready: bool = True) -> TeardownDriver:
        with self._lock:
            if self.driver is None or not self.driver.alive:
                drv, cfg = self._build()
                if self.driver is not None:
                    self.driver.stop()
                drv.start()
                self.driver = drv
                self._cfg = cfg
            drv = self.driver
        if wait_ready and not drv.status()["ready"]:
            self._wait_ready(drv)
        return drv

    def restart(
        self,
        map_arg: str | None = None,
        mod_id: str | None = None,
        layers: str | None = None,
        script: str | None = None,
    ) -> TeardownDriver:
        with self._lock:
            drv, cfg = self._build(map_arg=map_arg, mod_id=mod_id, layers=layers, script=script)
            if self.driver is not None:
                self.driver.stop()
                self.driver = None
            drv.start()
            self.driver = drv
            self._cfg = cfg
        self._wait_ready(drv)
        return drv

    def stop(self) -> None:
        with self._lock:
            if self.driver is not None:
                self.driver.stop()
                self.driver = None


class DriverHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, addr: tuple[str, int], session: DriverSession, token: str | None) -> None:
        super().__init__(addr, DriverHandler)
        self.session = session
        self.token = token
        port = self.server_address[1]
        self.allowed_hosts = {f"{addr[0]}:{port}", f"localhost:{port}", f"127.0.0.1:{port}"}


class DriverHandler(BaseHTTPRequestHandler):
    server: DriverHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict[str, Any]) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def _guard_request(self, mutating: bool) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts:
            self._json(403, {"ok": False, "error": "forbidden Host header"})
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {f"http://{h}" for h in self.server.allowed_hosts}:
            self._json(403, {"ok": False, "error": "cross-origin blocked"})
            return False
        path = urlparse(self.path).path
        if self.server.token and (mutating or path in ("/shot.jpg", "/log")):
            auth = self.headers.get("Authorization") or ""
            tok = auth[7:].strip() if auth.startswith("Bearer ") else (self.headers.get("X-Token") or "").strip()
            if tok != self.server.token:
                self._json(401, {"ok": False, "error": "unauthorized"})
                return False
        return True

    def do_GET(self) -> None:
        if not self._guard_request(mutating=False):
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        drv = self.server.session.driver

        if path in ("/", "/index.html"):
            self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        elif path == "/status":
            if drv is None:
                desk = "current" if self.server.session.args.visible else self.server.session.args.desktop
                self._json(200, {"alive": False, "pid": 0, "hwnd": 0, "ready": False, "size": [0, 0], "seq": 0, "fps": 0.0, "exit_code": None, "desktop": desk})
            else:
                self._json(200, drv.status())
        elif path == "/log":
            if drv is None:
                self._json(200, {"offset": 0, "text": ""})
                return
            try:
                since = int(qs["since"][0]) if "since" in qs else None
                lines = int(qs["lines"][0]) if "lines" in qs else None
            except ValueError:
                self._json(400, {"ok": False, "error": "invalid since/lines"})
                return
            grep = qs["grep"][0] if "grep" in qs else None
            offset, text = drv.read_log(since=since, lines=lines, grep=grep)
            self._json(200, {"offset": offset, "text": text})
        elif path == "/shot.jpg":
            if drv is None:
                self._json(503, {"ok": False, "error": "driver not started"})
                return
            fresh = qs.get("fresh", ["0"])[0] in ("1", "true", "yes")
            jpg, seq = drv.get_snapshot(fresh=fresh)
            if not jpg:
                self._json(503, {"ok": False, "error": "no frame available"})
                return
            self._send(200, jpg, "image/jpeg", {"X-Frame-Seq": str(seq)})
        elif path == "/stream.mjpg":
            if drv is None or not drv.alive:
                self._json(503, {"ok": False, "error": "driver not running"})
                return
            self.connection.settimeout(10.0)
            self.send_response(200)
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.end_headers()
            with drv.cond:
                drv.stream_clients += 1
            last_seq = -1
            try:
                while not drv.stop_event.is_set():
                    with drv.cond:
                        if not drv.alive:
                            break
                        if drv.seq == last_seq or not drv.latest_jpeg:
                            drv.cond.wait(timeout=1.0)
                        seq, jpg, alive = drv.seq, drv.latest_jpeg, drv.alive
                    if not alive:
                        break
                    if seq != last_seq and jpg:
                        last_seq = seq
                        hdr = f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                        self.wfile.write(hdr + jpg + b"\r\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            finally:
                with drv.cond:
                    drv.stream_clients = max(0, drv.stream_clients - 1)
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if not self._guard_request(mutating=True):
            return
        path = urlparse(self.path).path
        drv = self.server.session.driver
        if drv is None:
            self._json(503, {"ok": False, "error": "driver not started"})
            return
        if path == "/release":
            res = drv.dispatch_action({"release": True})
            res.pop("_status", None)
            self._json(200 if res.get("ok") else 503, res)
            return
        if path != "/act":
            self._json(404, {"ok": False, "error": "not found"})
            return

        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._json(415, {"ok": False, "error": "Content-Type must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid Content-Length"})
            return
        if length <= 0 or length > 65536:
            self._json(400, {"ok": False, "error": "body must be 1..65536 bytes"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"ok": False, "error": "JSON body must be an object"})
            return

        res = drv.dispatch_action(payload)
        status = int(res.pop("_status", 200 if res.get("ok") else 400))
        if "frames" in res:
            res["frames"] = [base64.b64encode(b).decode("ascii") for b in res["frames"]]
        self._json(status, res)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Teardown in an isolated background desktop with MJPEG stream, input API, and MCP server.")
    ap.add_argument("--teardown-dir", type=Path, default=None, help="Teardown install dir (auto-discovered via Steam if omitted)")
    ap.add_argument("--map", default="", help="Map XML path (defaults to bundled arena.xml)")
    ap.add_argument("--mod-id", default="", help="Mod ID (auto-derived from local mod folder if omitted)")
    ap.add_argument("--layers", default="", help="Optional scene layers")
    ap.add_argument("--script", default="data/script/sandbox.lua", help="Gamemode script path")
    ap.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8765, help="HTTP bind port (default: 8765)")
    ap.add_argument("--fps", type=float, default=15.0, help="Capture FPS (default: 15)")
    ap.add_argument("--width", type=int, default=1280, help="Max stream width in px (default: 1280)")
    ap.add_argument("--quality", type=int, default=82, help="JPEG quality 30..95 (default: 82)")
    ap.add_argument("--desktop", default="teardown_driver", help="Hidden Win32 desktop name (default: teardown_driver)")
    ap.add_argument("--visible", action="store_true", help="Run on current desktop instead of a hidden desktop")
    ap.add_argument("--logfile", type=Path, default=None, help="Dedicated Teardown log file path")
    ap.add_argument("--token", default=None, help="Optional bearer token required on /act, /release, /shot.jpg, /log")
    ap.add_argument("--mcp", action="store_true", help="Run as a stdio MCP server (lazy-starts Teardown; HTTP viewer still runs)")
    args = ap.parse_args(argv)

    td_dir = args.teardown_dir or find_teardown_dir()
    if not td_dir or not (td_dir / "teardown_modtest.exe").is_file():
        print("ERROR: Could not locate teardown_modtest.exe. Pass --teardown-dir or set TEARDOWN_DIR.", file=sys.stderr)
        return 2

    session = DriverSession(td_dir, args)
    server = DriverHTTPServer((args.host, args.port), session, args.token)

    if args.mcp:
        import teardown_driver_mcp
        threading.Thread(target=server.serve_forever, name="td-http", daemon=True).start()
        print(f"[teardown-driver] MCP mode ready (viewer: http://{args.host}:{server.server_address[1]})", file=sys.stderr, flush=True)
        try:
            return teardown_driver_mcp.serve(session)
        finally:
            server.shutdown()
            server.server_close()
            session.stop()

    def _shutdown(*_a: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except OSError:
            pass

    drv = session.ensure_started(wait_ready=False)
    print(f"[teardown-driver] PID={drv.pid} desktop={drv.desktop_name or 'current'} map={drv.map_path}", flush=True)
    print(f"[teardown-driver] Viewer: http://{args.host}:{server.server_address[1]}  (log: {drv.logfile})", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        session.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
