"""Background Teardown runner, D3D12 spectator stream, and zero-focus input bridge."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import io
import json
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
from urllib.parse import urlparse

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
    ("GetWindowRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    ("GetClientRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
    ("GetWindow", [wt.HWND, wt.UINT], wt.HWND),
    ("IsWindow", [wt.HWND], wt.BOOL),
    ("IsWindowVisible", [wt.HWND], wt.BOOL),
    ("GetWindowDC", [wt.HWND], wt.HDC),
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
PW_RENDERFULLCONTENT = 2

WM_CLOSE = 0x0010
WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
MOUSE_BTNS = {
    "left": (0x0201, 0x0202, 0x0001),   # WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON
    "right": (0x0204, 0x0205, 0x0002),  # WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON
}

VK_MAP: dict[str, int] = {
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{chr(c): c for c in range(ord("0"), ord("9") + 1)},
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
    "BACKSPACE": 0x08, "TAB": 0x09, "ENTER": 0x0D, "RETURN": 0x0D,
    "SHIFT": 0x10, "CTRL": 0x11, "ALT": 0x12, "ESC": 0x1B, "ESCAPE": 0x1B,
    "SPACE": 0x20, "END": 0x23, "HOME": 0x24,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    "INSERT": 0x2D, "DELETE": 0x2E,
}
EXTENDED_VKS = {0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}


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
        self.fps: float = 0.0
        self.stream_clients: int = 0
        self.last_demand: float = 0.0
        self.last_capture: float = 0.0

        self._held_keys: set[int] = set()
        self._held_buttons: set[str] = set()
        self._worker: threading.Thread | None = None

        # Cached GDI objects (owned exclusively by worker thread)
        self._gdi_key: tuple[int, int, int] = (0, 0, 0)
        self._mem_dc: int = 0
        self._bmp: int = 0
        self._old_bmp: int = 0
        self._buf: ctypes.Array[ctypes.c_char] | None = None

    def start(self) -> None:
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
        except Exception:
            kernel32.TerminateProcess(self.hproc, 1)
            raise
        finally:
            kernel32.CloseHandle(pi.hThread)

        self.alive = True
        self._worker = threading.Thread(target=self._worker_main, name="td-desktop-worker", daemon=True)
        self._worker.start()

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

    def get_snapshot(self, timeout: float = 2.0) -> tuple[bytes, int]:
        with self.cond:
            if not self.alive:
                return b"", 0
            now = time.monotonic()
            self.last_demand = now
            stale = (now - self.last_capture) > 0.35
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

    def dispatch_action(self, payload: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        done = threading.Event()
        result: dict[str, Any] = {}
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
            user32_or_gdi = gdi32.SelectObject(self._mem_dc, self._old_bmp)
            _ = user32_or_gdi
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
        best: tuple[int, int, int, int] | None = None  # (area, hwnd, w, h)

        def cb(hwnd: int, _lp: int) -> bool:
            nonlocal best
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == self.pid and user32.IsWindowVisible(hwnd):
                if user32.GetWindow(hwnd, GW_OWNER):
                    return True
                rc = wt.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    w, h = rc.right - rc.left, rc.bottom - rc.top
                    if w > 200 and h > 200 and (best is None or w * h > best[0]):
                        best = (w * h, hwnd, w, h)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return (best[1], best[2], best[3]) if best else None

    def _capture_frame(self, hwnd: int, w: int, h: int) -> bytes | None:
        hwnd_dc = user32.GetWindowDC(hwnd)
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

            if not user32.PrintWindow(hwnd, self._mem_dc, PW_RENDERFULLCONTENT):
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
            if w > self.max_width:
                nh = max(1, int(round(h * (self.max_width / w))))
                img = img.resize((self.max_width, nh), Image.Resampling.BILINEAR)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=self.jpeg_quality)
            return out.getvalue()
        finally:
            user32.ReleaseDC(hwnd, hwnd_dc)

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
        px = cw // 2 if x is None else (int(round(x * cw)) if isinstance(x, float) and 0.0 <= x <= 1.0 else int(x))
        py = ch // 2 if y is None else (int(round(y * ch)) if isinstance(y, float) and 0.0 <= y <= 1.0 else int(y))
        return max(0, min(cw - 1, px)), max(0, min(ch - 1, py))

    def _release_all(self, hwnd: int) -> None:
        if not self._valid_hwnd(hwnd):
            self._held_keys.clear()
            self._held_buttons.clear()
            return
        for vk in list(self._held_keys):
            self._post_key(hwnd, vk, False)
        for btn in list(self._held_buttons):
            _, up_msg, _ = MOUSE_BTNS[btn]
            user32.PostMessageW(hwnd, up_msg, 0, 0)
            self._held_buttons.discard(btn)

    def _exec_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        hwnd = self.hwnd
        if not self.alive or not self._valid_hwnd(hwnd):
            return {"ok": False, "error": "game window not ready"}

        if payload.get("release"):
            self._release_all(hwnd)
            return {"ok": True, "released": True}

        try:
            ms = int(payload.get("ms", 120))
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid ms"}
        ms = max(20, min(5000, ms))

        user32.PostMessageW(hwnd, WM_ACTIVATE, 1, 0)
        user32.PostMessageW(hwnd, WM_SETFOCUS, 0, 0)

        if "click" in payload:
            btn = str(payload["click"]).lower()
            if btn not in MOUSE_BTNS:
                return {"ok": False, "error": f"unsupported button {btn!r}; use left or right"}
            xy = self._client_xy(hwnd, payload.get("x"), payload.get("y"))
            if xy is None:
                return {"ok": False, "error": "GetClientRect failed"}
            dn_msg, up_msg, mk = MOUSE_BTNS[btn]
            lp = (xy[1] << 16) | (xy[0] & 0xFFFF)
            self._held_buttons.add(btn)
            try:
                user32.PostMessageW(hwnd, dn_msg, mk, lp)
                self.stop_event.wait(ms / 1000.0)
            finally:
                user32.PostMessageW(hwnd, up_msg, 0, lp)
                self._held_buttons.discard(btn)
            return {"ok": True, "click": btn, "pos": list(xy), "ms": ms}

        raw_keys = payload.get("keys")
        if raw_keys is None and "key" in payload:
            raw_keys = [payload["key"]]
        if not isinstance(raw_keys, list) or not raw_keys:
            return {"ok": False, "error": "provide 'click', 'key', or 'keys'"}

        vks: list[int] = []
        names: list[str] = []
        for item in raw_keys:
            name = str(item).strip().upper()
            vk = VK_MAP.get(name)
            if vk is None:
                return {"ok": False, "error": f"unknown key {item!r}"}
            vks.append(vk)
            names.append(name)

        try:
            for vk in vks:
                self._post_key(hwnd, vk, True)
            self.stop_event.wait(ms / 1000.0)
        finally:
            for vk in reversed(vks):
                self._post_key(hwnd, vk, False)
        return {"ok": True, "keys": names, "ms": ms}

    def _worker_main(self) -> None:
        if self.hdesk and not user32.SetThreadDesktop(self.hdesk):
            print(f"[teardown-driver] SetThreadDesktop failed (err={ctypes.get_last_error()})", file=sys.stderr, flush=True)
            self.stop_event.set()
            return

        frame_interval = 1.0 / self.target_fps
        fps_frames = 0
        fps_t0 = time.monotonic()

        try:
            while not self.stop_event.is_set():
                t0 = time.monotonic()
                if not self._poll_alive():
                    if self.exit_code == 53:
                        print("[teardown-driver] ERROR: exited with code 53 (is Steam running?)", file=sys.stderr, flush=True)
                    break

                # Locate or validate game HWND
                hwnd = self.hwnd
                if not self._valid_hwnd(hwnd):
                    win = self._find_main_window()
                    with self.cond:
                        self.hwnd = win[0] if win else 0
                        self.size = (win[1], win[2]) if win else (0, 0)
                    hwnd = self.hwnd
                else:
                    rc = wt.RECT()
                    if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                        w, h = rc.right - rc.left, rc.bottom - rc.top
                        if w > 0 and h > 0:
                            with self.cond:
                                self.size = (w, h)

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

                # Capture frame when at least one viewer/snapshot recently demanded frames (or first boot frame)
                with self.cond:
                    want_frame = self.seq == 0 or self.stream_clients > 0 or (time.monotonic() - self.last_demand < 3.0)
                    w, h = self.size
                if hwnd and w > 0 and h > 0 and want_frame:
                    try:
                        jpg = self._capture_frame(hwnd, w, h)
                    except Exception:
                        jpg = None
                    if jpg:
                        fps_frames += 1
                        now = time.monotonic()
                        fps_val = None
                        if now - fps_t0 >= 1.0:
                            fps_val = fps_frames / (now - fps_t0)
                            fps_frames = 0
                            fps_t0 = now
                        with self.cond:
                            self.latest_jpeg = jpg
                            self.seq += 1
                            self.last_capture = time.monotonic()
                            if fps_val is not None:
                                self.fps = fps_val
                            self.cond.notify_all()

                sleep_s = max(0.005, frame_interval - (time.monotonic() - t0))
                self.stop_event.wait(sleep_s)
        finally:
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
let streaming=false;
function attach(){streaming=true;img.style.display='block';img.src='/stream.mjpg?t='+Date.now();}
img.onerror=()=>{streaming=false;setTimeout(()=>{if(!streaming)poll();},1000);};
async function poll(){
  try{
    const r=await fetch('/status',{cache:'no-store'});
    const s=await r.json();
    if(s.ready){
      hud.className='hud live';
      txt.textContent=`LIVE | ${s.fps} fps | ${s.size[0]}x${s.size[1]} | ${s.desktop}`;
      if(!streaming)attach();
    }else if(s.alive){
      hud.className='hud'; txt.textContent='Booting Teardown...';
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


class DriverHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], driver: TeardownDriver, token: str | None) -> None:
        super().__init__(addr, DriverHandler)
        self.driver = driver
        self.token = token
        self.allowed_hosts = {f"{addr[0]}:{addr[1]}", f"localhost:{addr[1]}", f"127.0.0.1:{addr[1]}"}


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
        if self.server.token and (mutating or urlparse(self.path).path == "/shot.jpg"):
            auth = self.headers.get("Authorization") or ""
            tok = auth[7:].strip() if auth.startswith("Bearer ") else (self.headers.get("X-Token") or "").strip()
            if tok != self.server.token:
                self._json(401, {"ok": False, "error": "unauthorized"})
                return False
        return True

    def do_GET(self) -> None:
        if not self._guard_request(mutating=False):
            return
        path = urlparse(self.path).path
        drv = self.server.driver

        if path in ("/", "/index.html"):
            self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        elif path == "/status":
            self._json(200, drv.status())
        elif path == "/shot.jpg":
            jpg, seq = drv.get_snapshot()
            if not jpg:
                self._json(503, {"ok": False, "error": "no frame available"})
                return
            self._send(200, jpg, "image/jpeg", {"X-Frame-Seq": str(seq)})
        elif path == "/stream.mjpg":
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
        if path == "/release":
            res = self.server.driver.dispatch_action({"release": True})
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
        if length <= 0 or length > 4096:
            self._json(400, {"ok": False, "error": "body must be 1..4096 bytes"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"ok": False, "error": "JSON body must be an object"})
            return

        res = self.server.driver.dispatch_action(payload)
        self._json(200 if res.get("ok") else 400, res)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Run Teardown in an isolated background desktop with MJPEG stream & input API.")
    ap.add_argument("--teardown-dir", type=Path, default=None, help="Teardown install dir (auto-discovered via Steam if omitted)")
    ap.add_argument("--map", default="", help="Map XML/.bin path (defaults to stock data/bin/lee_sandbox.bin)")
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
    ap.add_argument("--token", default=None, help="Optional bearer token required on /act, /release, /shot.jpg")
    args = ap.parse_args()

    td_dir = args.teardown_dir or find_teardown_dir()
    if not td_dir or not (td_dir / "teardown_modtest.exe").is_file():
        print("ERROR: Could not locate teardown_modtest.exe. Pass --teardown-dir or set TEARDOWN_DIR.", file=sys.stderr)
        return 2

    if args.map:
        map_p = Path(args.map)
        if not map_p.is_file() and not (td_dir / args.map).is_file():
            print(f"ERROR: Map file not found: {args.map}", file=sys.stderr)
            return 2
        map_str = str(map_p.resolve()) if map_p.is_file() else args.map
        mod_id = args.mod_id or (f"local-{map_p.resolve().parent.name}" if map_p.is_file() else "builtin")
    else:
        default_arena = Path(__file__).resolve().parent / "arena.xml"
        map_str = str(default_arena)
        mod_id = args.mod_id or "builtin"

    logfile = args.logfile or (Path(tempfile.gettempdir()) / f"teardown_driver_{args.port}.log")
    desktop = None if args.visible else args.desktop

    driver = TeardownDriver(
        teardown_dir=td_dir, map_path=map_str, mod_id=mod_id, layers=args.layers,
        script=args.script, logfile=logfile, desktop_name=desktop,
        target_fps=args.fps, max_width=args.width, jpeg_quality=args.quality,
    )

    server = DriverHTTPServer((args.host, args.port), driver, args.token)

    def _shutdown(*_a: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except OSError:
            pass

    driver.start()
    print(f"[teardown-driver] PID={driver.pid} desktop={desktop or 'current'} map={map_str}", flush=True)
    print(f"[teardown-driver] Viewer: http://{args.host}:{args.port}  (log: {logfile})", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        driver.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
