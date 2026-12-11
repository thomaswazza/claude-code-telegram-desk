"""Shared helpers for the relay. Standard library only.

A single process (relay_daemon.py) polls the Telegram bot. The Claude Code
hooks (hook.py) only send messages and read or write small files in state/.
"""
import ctypes
import json
import os
import pathlib
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes

ROOT = pathlib.Path(__file__).resolve().parent
STATE = ROOT / "state"
INBOX = STATE / "inbox"          # pending replies: <session_id>.<message_id>.txt
MAP = STATE / "map"              # Telegram message -> session: <message_id>.json
SESSIONS = STATE / "sessions"    # last notification sent by each session
LIVE = STATE / "live"            # current state of each open session, for /status
TRACKING = STATE / "tracking"    # your messages being processed, per session (reactions)
QUESTIONS = STATE / "questions"  # multiple-choice questions sent: <message_id>.json
ANSWERS = STATE / "answers"      # buttons tapped, per session: <session_id>.json
ONE_OFF = STATE / "one_off"      # relay is off, but you wrote to this session: <session_id>
CONFIRM = STATE / "confirm"      # one-time codes behind confirmation buttons
ON_FLAG = STATE / "on"           # present = relay switched on

# Asks Claude to start its reply with one status emoji, shown first on the phone.
STATUS_EMOJI_RULE = ("Start your reply with a single emoji that says where you are: "
                     "✅ done, ❓ you need the user to continue, ⚠️ problem or blocker, "
                     "💡 suggestion or idea.")
# Reaction left on your message once the answer is out, from the answer's emoji.
FINAL_REACTION = {"❓": "🤔", "⚠️": "😨", "⚠": "😨"}

for d in (INBOX, MAP, SESSIONS, LIVE, TRACKING, QUESTIONS, ANSWERS, ONE_OFF, CONFIRM):
    d.mkdir(parents=True, exist_ok=True)


def _load_env_file():
    values = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


_ENV = _load_env_file()


def setting(name, default=None):
    """Environment variable first, then .env next to the scripts, then default."""
    return os.environ.get(name) or _ENV.get(name) or default


def token():
    t = setting("TELEGRAM_BOT_TOKEN")
    if not t:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing (see .env.example)")
    return t


def owner_id():
    # The only Telegram account allowed to talk to the bot.
    o = str(setting("TELEGRAM_OWNER_ID", "")).strip()
    if not o.isascii() or not o.isdigit():
        raise RuntimeError("TELEGRAM_OWNER_ID is missing or not a number (see .env.example)")
    return o


def api(method, http_timeout=30, **params):
    url = f"https://api.telegram.org/bot{token()}/{method}"
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items()}
    ).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=http_timeout) as r:
            res = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Never let the URL (which contains the token) end up in an error message.
        try:
            desc = json.loads(e.read().decode("utf-8")).get("description", "")
        except Exception:
            desc = ""
        raise RuntimeError(f"Telegram {method} failed: HTTP {e.code} {desc}".strip()) from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Telegram {method} failed: {e.reason}") from None
    if not res.get("ok"):
        raise RuntimeError(res.get("description", "Telegram error"))
    return res["result"]


def send(text, **extra):
    return api("sendMessage", chat_id=owner_id(), text=text[:4000], **extra)


def react(chat_id, message_id, emoji):
    # Reaction on your message. Never blocking: errors are ignored.
    try:
        api("setMessageReaction", chat_id=chat_id, message_id=message_id,
            reaction=[{"type": "emoji", "emoji": emoji}])
    except Exception:
        pass


def write_json(path, obj):
    # Unique temp name: the hook and the daemon (several threads) may write the same file.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: the target is open in another process
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def post_to_inbox(sid, message_id, text):
    # One file per message, written atomically: the waiting hook never sees half a message.
    path = INBOX / f"{sid}.{int(message_id)}.txt"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def take_inbox(sid):
    # All pending messages for a session, oldest first, joined. None if there are none.
    texts = []
    files = [f for f in INBOX.glob(f"{sid}.*.txt") if f.name.split(".")[-2].isdigit()]
    for f in sorted(files, key=lambda p: int(p.name.split(".")[-2])):
        claimed = f.with_name(f.name + ".taken")  # claim first: never delivered twice
        try:
            os.replace(f, claimed)
        except OSError:
            continue  # locked: picked up on the next poll
        try:
            texts.append(claimed.read_text(encoding="utf-8").strip())
        finally:
            claimed.unlink(missing_ok=True)
    texts = [t for t in texts if t]
    return "\n\n".join(texts) or None


def track(sid, msg, emoji):
    # Remembers your message so its reaction can change as the work progresses.
    path = TRACKING / f"{sid}.json"
    s = read_json(path) or {"read": False, "messages": []}
    s["messages"].append([msg["chat"]["id"], msg["message_id"]])
    write_json(path, s)
    react(msg["chat"]["id"], msg["message_id"], emoji)


def advance(sid, emoji, done=False):
    # Moves your tracked messages to the next step. done=True: the reply has been sent.
    path = TRACKING / f"{sid}.json"
    s = read_json(path)
    if not s:
        return
    for chat, mid in s["messages"]:
        react(chat, mid, emoji)
    if done:
        path.unlink(missing_ok=True)
    else:
        s["read"] = True
        write_json(path, s)


def in_progress(sid):
    # True if the session is currently working on one of your messages.
    return bool((read_json(TRACKING / f"{sid}.json") or {}).get("read", False))


def lead_emoji(text):
    # (emoji, rest): the emoji Claude put first, otherwise a guessed one
    # (❓ if the reply ends with a question, ✅ otherwise). Bullets and arrows don't count.
    s = text.lstrip()
    word = s.split(None, 1)[0] if s else ""
    if word and len(word) <= 8 and all(unicodedata.category(ch) in ("So", "Sk", "Mn", "Cf")
                                        for ch in word):
        return word, s[len(word):].lstrip()
    return ("❓" if s.rstrip().endswith("?") else "✅"), s


def is_on(sid=None):
    # On for every session, or only for the session you just wrote to.
    return ON_FLAG.exists() or bool(sid and (ONE_OFF / sid).exists())


def home_dir():
    return pathlib.Path(setting("RELAY_HOME_DIR") or pathlib.Path.home())


def label_for(cwd):
    if not cwd:
        return "?"
    p = pathlib.Path(cwd)
    try:
        if p.resolve() == home_dir().resolve():
            return "Home"
    except Exception:
        pass
    return p.name or "?"


def latest_session():
    files = sorted(SESSIONS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in files:
        s = read_json(f)
        if s:
            return s
    return None


# --- Windows processes -------------------------------------------------------

SYSTEM32 = pathlib.Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
POWERSHELL = str(SYSTEM32 / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def system_tool(name):
    # Full path to a Windows tool, so a file with the same name elsewhere is never run.
    return str(SYSTEM32 / name)


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_k32.CloseHandle.argtypes = (wintypes.HANDLE,)
_k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_k32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
_k32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                            ctypes.POINTER(wintypes.DWORD))


def process_identity(pid):
    """(exe name, creation time) of a running process, or None if it is gone.

    A process id can be reused by Windows once the process has exited: the pair
    (name, creation time) tells the original process from a newcomer.
    """
    if not pid:
        return None
    h = _k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        _k32.GetExitCodeProcess(h, ctypes.byref(code))
        if code.value != 259:  # STILL_ACTIVE
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _k32.GetProcessTimes(h, *(ctypes.byref(t) for t in times)):
            return None
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        name = ""
        if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            name = pathlib.PureWindowsPath(buf.value).name.lower()
        return name, created
    finally:
        _k32.CloseHandle(h)


def session_process_alive(live):
    """True only if the claude.exe recorded for this session is still the same process."""
    ident = process_identity(live.get("pid"))
    return bool(ident) and ident[0] == "claude.exe" and ident[1] == live.get("created")


# --- One-time confirmation codes ---------------------------------------------

def new_confirmation(action, ttl=300):
    # Code carried by a "Yes" button; valid once, for a few minutes.
    code = secrets.token_hex(6)
    write_json(CONFIRM / f"{code}.json", {"action": action, "expires": time.time() + ttl})
    return code


def use_confirmation(code, action):
    if not (code.isascii() and code.isalnum()):
        return False
    path = CONFIRM / f"{code}.json"
    entry = read_json(path)
    path.unlink(missing_ok=True)
    for old in CONFIRM.glob("*.json"):  # housekeeping
        if (read_json(old) or {}).get("expires", 0) < time.time():
            old.unlink(missing_ok=True)
    return bool(entry) and entry.get("action") == action and entry.get("expires", 0) > time.time()
