"""Types a message into an open Claude Code terminal, as if typed on the keyboard,
then presses Enter.

Works with any Windows terminal (classic console, Windows Terminal, VS Code, Zed):
we attach to the console of the claude.exe process and write key events to it.
Only processes owned by the current user can be reached.

    python inject.py <pid> <text>     (manual test)
"""
import ctypes
import sys
import threading
from ctypes import wintypes

k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.restype = wintypes.HANDLE
k.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
k.CloseHandle.argtypes = (wintypes.HANDLE,)
k.AttachConsole.argtypes = (wintypes.DWORD,)
LOCK = threading.Lock()  # a process can be attached to only one console at a time


class KEY_EVENT_RECORD(ctypes.Structure):
    _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD),
                ("wVirtualKeyCode", wintypes.WORD), ("wVirtualScanCode", wintypes.WORD),
                ("uChar", wintypes.WCHAR), ("dwControlKeyState", wintypes.DWORD)]


class _EV(ctypes.Union):
    _fields_ = [("KeyEvent", KEY_EVENT_RECORD), ("_pad", ctypes.c_byte * 16)]


class INPUT_RECORD(ctypes.Structure):
    _fields_ = [("EventType", wintypes.WORD), ("Event", _EV)]


def _records(text):
    # Line breaks would submit the message too early: flatten them.
    text = " ".join(text.split())
    recs = []
    for ch in text + "\r":
        vk = 0x0D if ch == "\r" else 0
        for down in (True, False):
            r = INPUT_RECORD()
            r.EventType = 1  # KEY_EVENT
            e = r.Event.KeyEvent
            e.bKeyDown, e.wRepeatCount, e.wVirtualKeyCode = down, 1, vk
            e.uChar = ch
            recs.append(r)
    return recs


def type_into(pid, text):
    """Returns None on success, otherwise an error message."""
    with LOCK:
        k.FreeConsole()
        if not k.AttachConsole(int(pid)):
            return f"console not found (error {ctypes.get_last_error()})"
        try:
            h = k.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
            if h in (None, wintypes.HANDLE(-1).value):
                return "console input not reachable"
            recs = _records(text)
            arr = (INPUT_RECORD * len(recs))(*recs)
            n = wintypes.DWORD()
            try:
                ok = k.WriteConsoleInputW(h, arr, len(recs), ctypes.byref(n))
            finally:
                k.CloseHandle(h)
            return None if ok else f"write refused (error {ctypes.get_last_error()})"
        finally:
            k.FreeConsole()


if __name__ == "__main__":
    print(type_into(sys.argv[1], " ".join(sys.argv[2:])) or "ok")
