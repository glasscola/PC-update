"""Small Windows integration layer using the standard library only."""
from __future__ import annotations
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import subprocess
import sys
import threading
import winreg

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PCUpdateManager"
MUTEX_NAME = r"Local\PCUpdateManager-v1-Instance"
EVENT_NAME = r"Local\PCUpdateManager-v1-Show"
u = C.WinDLL("user32", use_last_error=True)
k = C.WinDLL("kernel32", use_last_error=True)
s = C.WinDLL("shell32", use_last_error=True)
LRESULT = C.c_ssize_t
WNDPROC = C.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)


class GUID(C.Structure):
    _fields_ = [("a", W.DWORD), ("b", W.WORD), ("c", W.WORD), ("d", W.BYTE * 8)]


class NID(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT), ("uFlags", W.UINT),
                ("uCallbackMessage", W.UINT), ("hIcon", W.HICON), ("szTip", W.WCHAR * 128),
                ("dwState", W.DWORD), ("dwStateMask", W.DWORD), ("szInfo", W.WCHAR * 256),
                ("uVersion", W.UINT), ("szInfoTitle", W.WCHAR * 64), ("dwInfoFlags", W.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", W.HICON)]


class WNDCLASS(C.Structure):
    _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", C.c_int),
                ("cbWndExtra", C.c_int), ("hInstance", W.HINSTANCE), ("hIcon", W.HICON),
                ("hCursor", W.HANDLE), ("hbrBackground", W.HBRUSH), ("lpszMenuName", W.LPCWSTR),
                ("lpszClassName", W.LPCWSTR)]


def bind(dll, name, result, args):
    func = getattr(dll, name)
    func.restype, func.argtypes = result, args
    return func


bind(k, "CreateMutexW", W.HANDLE, [C.c_void_p, W.BOOL, W.LPCWSTR])
bind(k, "OpenMutexW", W.HANDLE, [W.DWORD, W.BOOL, W.LPCWSTR])
bind(k, "ReleaseMutex", W.BOOL, [W.HANDLE])
bind(k, "CreateEventW", W.HANDLE, [C.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR])
bind(k, "SetEvent", W.BOOL, [W.HANDLE])
bind(k, "WaitForSingleObject", W.DWORD, [W.HANDLE, W.DWORD])
bind(k, "CloseHandle", W.BOOL, [W.HANDLE])
bind(k, "GetModuleHandleW", W.HMODULE, [W.LPCWSTR])
bind(u, "DefWindowProcW", LRESULT, [W.HWND, W.UINT, W.WPARAM, W.LPARAM])
bind(u, "RegisterClassW", W.ATOM, [C.POINTER(WNDCLASS)])
bind(u, "CreateWindowExW", W.HWND, [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, C.c_int, C.c_int,
                                  C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, C.c_void_p])
bind(u, "DestroyWindow", W.BOOL, [W.HWND])
bind(u, "GetMessageW", W.BOOL, [C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT])
bind(u, "TranslateMessage", W.BOOL, [C.POINTER(W.MSG)])
bind(u, "DispatchMessageW", LRESULT, [C.POINTER(W.MSG)])
bind(u, "PostMessageW", W.BOOL, [W.HWND, W.UINT, W.WPARAM, W.LPARAM])
bind(u, "PostQuitMessage", None, [C.c_int])
bind(u, "LoadIconW", W.HICON, [W.HINSTANCE, C.c_void_p])
bind(u, "LoadImageW", W.HANDLE, [W.HINSTANCE, W.LPCWSTR, W.UINT, C.c_int, C.c_int, W.UINT])
bind(u, "DestroyIcon", W.BOOL, [W.HICON])
bind(u, "CreatePopupMenu", W.HMENU, [])
bind(u, "AppendMenuW", W.BOOL, [W.HMENU, W.UINT, C.c_size_t, W.LPCWSTR])
bind(u, "TrackPopupMenu", W.UINT, [W.HMENU, W.UINT, C.c_int, C.c_int, C.c_int, W.HWND, C.c_void_p])
bind(u, "SetForegroundWindow", W.BOOL, [W.HWND])
bind(u, "GetCursorPos", W.BOOL, [C.POINTER(W.POINT)])
bind(u, "DestroyMenu", W.BOOL, [W.HMENU])
bind(u, "RegisterWindowMessageW", W.UINT, [W.LPCWSTR])
bind(s, "Shell_NotifyIconW", W.BOOL, [W.DWORD, C.POINTER(NID)])


def msi_busy():
    handle = k.OpenMutexW(0x00100001, False, r"Global\_MSIExecute")
    if not handle:
        return False
    try:
        wait = k.WaitForSingleObject(handle, 0)
        if wait in (0, 0x80):
            k.ReleaseMutex(handle)
        return wait == 0x102
    finally:
        k.CloseHandle(handle)


class SingleInstance:
    def __init__(self, version=None):
        self.mutex = k.CreateMutexW(None, False, MUTEX_NAME)
        if not self.mutex:
            raise C.WinError(C.get_last_error())
        self.existing = C.get_last_error() == 183
        self.event = k.CreateEventW(None, False, False, EVENT_NAME)
        if not self.event:
            k.CloseHandle(self.mutex)
            raise C.WinError(C.get_last_error())
        self.version_mutex = None
        self.same_version = False
        if version:
            if self.existing:
                marker = k.OpenMutexW(0x00100000, False, MUTEX_NAME + "-" + version)
                self.same_version = bool(marker)
                if marker:
                    k.CloseHandle(marker)
            else:
                self.version_mutex = k.CreateMutexW(None, False, MUTEX_NAME + "-" + version)
        if self.existing:
            k.SetEvent(self.event)

    def requested(self):
        return k.WaitForSingleObject(self.event, 0) == 0

    def close(self):
        if self.version_mutex:
            k.CloseHandle(self.version_mutex)
        k.CloseHandle(self.event)
        k.CloseHandle(self.mutex)


def startup_command():
    if getattr(sys, "frozen", False):
        args = [sys.executable, "--background"]
    else:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        args = [str(pythonw if pythonw.exists() else sys.executable), str(Path(__file__).with_name("app.py")), "--background"]
    return subprocess.list2cmdline(args)


def startup_value():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0]
    except FileNotFoundError:
        return ""


def set_startup(enabled):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, access=winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass


def user_busy():
    """True while a full-screen app, game or presentation is in front.

    Uses the shell's own notification state, the same signal Windows uses to
    hold back its notifications (QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN,
    QUNS_PRESENTATION_MODE).
    """
    state = C.c_int(0)
    try:
        if s.SHQueryUserNotificationState(C.byref(state)) != 0:
            return False
    except (AttributeError, OSError):
        return False
    return state.value in (2, 3, 4)


class Tray:
    MESSAGE = 0x8000 + 23

    def __init__(self, callback, icon_path=None):
        self.callback, self.icon_path = callback, icon_path
        self.hwnd = None
        self.ready = threading.Event()
        self.error = None
        self.nid = None
        self.api_lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True, name="tray")
        self.thread.start()
        self.ready.wait(5)

    def _add(self):
        self.nid.uFlags = 1 | 2 | 4 | 0x80
        if not s.Shell_NotifyIconW(0, C.byref(self.nid)):
            raise C.WinError(C.get_last_error())
        self.nid.uVersion = 4
        s.Shell_NotifyIconW(4, C.byref(self.nid))

    def _run(self):
        owned_icon = None
        try:
            taskbar_created = u.RegisterWindowMessageW("TaskbarCreated")

            @WNDPROC
            def proc(hwnd, message, wp, lp):
                try:
                    if message == self.MESSAGE:
                        event = lp & 0xFFFF
                        if event == 0x405:  # NIN_BALLOONUSERCLICK: open the announced items
                            self.callback("balloon")
                        elif event in (0x202, 0x203, 0x400, 0x401):
                            self.callback("show")
                        elif event in (0x205, 0x7B):
                            menu = u.CreatePopupMenu()
                            for command, title in [(1, "업데이트 목록 열기"), (2, "지금 검사"), (3, "완전히 종료")]:
                                u.AppendMenuW(menu, 0, command, title)
                            point = W.POINT()
                            u.GetCursorPos(C.byref(point))
                            u.SetForegroundWindow(hwnd)
                            command = u.TrackPopupMenu(menu, 0x100 | 0x2, point.x, point.y, 0, hwnd, None)
                            u.DestroyMenu(menu)
                            if command:
                                self.callback({1: "show", 2: "scan", 3: "exit"}[command])
                            u.PostMessageW(hwnd, 0, 0, 0)
                        return 0
                    if message == taskbar_created and self.nid:
                        with self.api_lock:
                            self._add()
                        return 0
                    if message == 0x10:
                        u.DestroyWindow(hwnd)
                        return 0
                    if message == 2:
                        if self.nid:
                            s.Shell_NotifyIconW(2, C.byref(self.nid))
                        u.PostQuitMessage(0)
                        return 0
                except Exception:
                    # Don't let exceptions unwind across a native callback.
                    self.callback("tray_error")
                return u.DefWindowProcW(hwnd, message, wp, lp)

            self.proc = proc  # Keep callback alive for the native message loop.
            instance = k.GetModuleHandleW(None)
            name = "PCUpdateManagerTray" + str(os.getpid())
            wc = WNDCLASS()
            wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = proc, instance, name
            if not u.RegisterClassW(C.byref(wc)):
                raise C.WinError(C.get_last_error())
            self.hwnd = u.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0, None, None, instance, None)
            if not self.hwnd:
                raise C.WinError(C.get_last_error())
            if self.icon_path:
                owned_icon = u.LoadImageW(None, str(self.icon_path), 1, 32, 32, 0x10)
            self.nid = NID()
            self.nid.cbSize, self.nid.hWnd, self.nid.uID = C.sizeof(NID), self.hwnd, 1
            self.nid.uCallbackMessage = self.MESSAGE
            self.nid.hIcon = owned_icon or u.LoadIconW(None, C.c_void_p(32516))
            self.nid.szTip = "PC Update Manager · 업데이트 확인"
            with self.api_lock:
                self._add()
            self.ready.set()
            msg = W.MSG()
            while u.GetMessageW(C.byref(msg), None, 0, 0) > 0:
                u.TranslateMessage(C.byref(msg))
                u.DispatchMessageW(C.byref(msg))
        except Exception as exc:
            self.error = str(exc)
            self.ready.set()
        finally:
            if owned_icon:
                u.DestroyIcon(owned_icon)

    @property
    def available(self):
        return self.ready.is_set() and not self.error and self.thread.is_alive() and bool(self.hwnd)

    def notify(self, title, message):
        if not self.available:
            return False
        with self.api_lock:
            self.nid.uFlags = 0x10
            self.nid.szInfoTitle, self.nid.szInfo = title[:63], message[:255]
            self.nid.dwInfoFlags = 1 | 0x80  # Information + respect quiet time.
            return bool(s.Shell_NotifyIconW(1, C.byref(self.nid)))

    def close(self):
        if self.hwnd and self.thread.is_alive():
            u.PostMessageW(self.hwnd, 0x10, 0, 0)
            self.thread.join(2)
