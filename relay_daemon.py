"""Listens to the Telegram bot for the whole computer and routes each message
to the right Claude Code session. Start it once, at Windows sign-in.

    pythonw relay_daemon.py           start (no window)
    python relay_daemon.py --stop     stop the running daemon

Commands (see set_menu.py):
  /on        switch on: sessions message you when they finish or need you
  /off       switch off: back to the computer
  /status    state of every open session
  /terminals pick the session your next messages go to
  /new       new conversation in the home folder: /new your request
  /folders   new conversation in a folder of RELAY_PROJECTS_DIR
  /awake     keep the computer awake: no sleep, no auto-lock (toggle)
  /sleepwarn warn N minutes before the computer goes to sleep: /sleepwarn 2
  /close     close a session (asks for confirmation)
  /shutdown  shut the computer down in 60 s (asks for confirmation)
  /cancel    cancel a pending shutdown

Reply (swipe -> Reply) to a session's message = write to that session.
A message that is not a reply goes to the last session that wrote to you.
Voice notes are transcribed locally (optional, transcribe.py) and handled as text.
If the session is no longer waiting (30 min passed, terminal closed), the daemon
resumes the conversation in the background (claude -p --resume) and sends you the answer.
"""
import ctypes
import json
import os
import pathlib
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as c  # noqa: E402
from hook import plain  # noqa: E402
import inject  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
LOG = c.STATE / "daemon.log"
PID_FILE = c.STATE / "daemon.pid"
AWAKE = c.STATE / "awake"               # present = keep the computer awake
WARN_FILE = c.STATE / "sleep-warning"   # minutes of warning before sleep (0 = off), 2 by default
IMAGES = c.STATE / "images"             # images received on Telegram, readable by the sessions
VOICE_DIR = c.STATE / "voice"           # voice notes being transcribed, deleted right after
WHISPER_PY = pathlib.Path(c.setting("WHISPER_PYTHON") or HERE / "whisper-venv" / "Scripts" / "python.exe")
TRANSCRIBE = HERE / "transcribe.py"

MAX_RUN = 30 * 60        # longest background run
MAX_FILE = 20 * 1024 * 1024   # Telegram bots cannot download bigger files
KEEP_IMAGES = 7 * 24 * 3600
NO_WINDOW = 0x08000000   # CREATE_NO_WINDOW
SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,100}")
# Permission mode for background runs (claude -p). "default" refuses anything that would
# need your approval. Read the README before changing it.
PERMISSION_MODE = c.setting("RELAY_PERMISSION_MODE", "default")
TELEGRAM_NOTE = ("[Message from the user, sent from Telegram. They are away from the computer "
                 "and will read your reply on their phone: start with the result in one short "
                 "sentence, no formatting, and keep it brief. Nobody can grant permissions "
                 "during this reply. " + c.STATUS_EMOJI_RULE + "]\n\n")

RUNNING = set()          # sessions a background run is currently answering for
LOCK = threading.Lock()
VOICE_QUEUE = queue.Queue()
SLEEP_DELAYS = {"t": 0, "ac": 0, "dc": 0}
ICONS = {"permission": "⚠️", "question": "☑️", "waiting": "🔔", "done": "✅", "working": "⏳", "idle": "💤"}
ORDER = ["permission", "question", "waiting", "done", "working", "idle"]


def log(msg):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def single_instance():
    # A reserved local port acts as a lock: a second daemon exits.
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", int(c.setting("RELAY_LOCK_PORT", "47613"))))
    except OSError:
        sys.exit("The relay is already running.")
    return s


def stop_running_daemon():
    info = c.read_json(PID_FILE) or {}
    ident = c.process_identity(info.get("pid"))
    if not ident or ident[1] != info.get("created"):
        print("The relay is not running.")
        return
    subprocess.run([c.system_tool("taskkill.exe"), "/T", "/F", "/PID", str(info["pid"])],
                   capture_output=True, stdin=subprocess.DEVNULL)
    PID_FILE.unlink(missing_ok=True)
    print("Relay stopped.")


def ago(t):
    m = int((time.time() - (t or time.time())) / 60)
    return "just now" if m < 1 else (f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d}")


def live_sessions(include_background=True):
    rows = []
    for f in c.LIVE.glob("*.json"):
        s = c.read_json(f)
        if not s:
            continue
        if not c.session_process_alive(s):
            f.unlink(missing_ok=True)  # terminal closed (or never identified)
            continue
        if include_background or not s.get("background"):
            rows.append(s)
    return rows


def pc_locked():
    # WTSSessionInfoEx (25) on the console session: SessionFlags 0 = locked,
    # 1 = unlocked. None if Windows cannot tell.
    try:
        wts = ctypes.windll.wtsapi32
        sid = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
        buf, n = ctypes.c_void_p(), ctypes.c_ulong()
        if not wts.WTSQuerySessionInformationW(None, sid, 25, ctypes.byref(buf), ctypes.byref(n)):
            return None
        try:
            flags = ctypes.cast(buf, ctypes.POINTER(ctypes.c_long))[3]
        finally:
            wts.WTSFreeMemory(buf)
        return {0: True, 1: False}.get(flags)
    except Exception:
        return None


def status_text():
    rows = live_sessions()   # background sessions (/folders, /new, resumes) too
    state = "on" if c.is_on() else "off"
    locked = pc_locked()
    settings = (("☀️ Kept awake" if AWAKE.exists() else "😴 Normal sleep") + " · "
                + {True: "🔒 Locked", False: "🔓 Unlocked"}.get(locked, "❔ Lock state unknown"))
    if not rows:
        return f"Relay {state}. No open session.\n{settings}"
    rows.sort(key=lambda s: (ORDER.index(s.get("state")) if s.get("state") in ORDER else len(ORDER),
                             -(s.get("since") or 0)))
    lines = [f"{len(rows)} session(s), relay {state}\n{settings}"]
    for s in rows:
        st = s.get("state", "idle")
        t = ago(s.get("since"))
        if st == "working":
            p = s.get("prompt") or ""
            if p.startswith("[Message from the user, sent from Telegram"):
                p = ""   # note added by the relay: tells you nothing
            d = f"working for {t}" + (f": {p}" if p else "")
        elif st == "permission":
            d = f"waiting for your approval on the computer ({t})"
        elif st == "question":
            d = f"waiting for a multiple-choice answer on the computer ({t})"
        elif st in ("done", "waiting"):
            d = f"finished {t} ago" + (f": {s['summary']}" if s.get("summary") else "")
        else:
            d = "open, idle"
        bg = " (background, no window)" if s.get("background") else ""
        lines.append(f"\n{ICONS.get(st, '•')} {s.get('label', '?')}{bg}\n{d}")
    return "\n".join(lines)[:4000]


def find_on_path(filename):
    # Searches PATH only (never the current folder, unlike shutil.which on Python < 3.12).
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if folder and os.path.isabs(folder):
            candidate = pathlib.Path(folder) / filename
            if candidate.is_file():
                return str(candidate)
    return None


def claude_exe():
    # The native claude.exe: native installer (on PATH) or inside the npm package.
    npm = (pathlib.Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@anthropic-ai"
           / "claude-code" / "bin" / "claude.exe")
    return (c.setting("CLAUDE_PATH") or find_on_path("claude.exe")
            or (str(npm) if npm.is_file() else None))


def resume(session, text, fork, msg):
    # Has the session answer in the background (claude -p --resume), then sends the
    # answer to Telegram. The message sent is linked to the resulting session, so the
    # conversation goes on whether you reply to it or not.
    sid = session.get("session_id")
    label = session.get("label", "?")
    cwd = session.get("cwd") or str(c.home_dir())
    if not os.path.isdir(cwd):
        cwd = str(c.home_dir())
    exe = claude_exe()
    if not exe:
        with LOCK:
            RUNNING.discard(sid)
        c.send(f"❌ {label}\nclaude.exe not found: set CLAUDE_PATH in .env.")
        return
    cmd = [exe, "-p", "--output-format", "json", "--permission-mode", PERMISSION_MODE]
    if sid:
        cmd += ["--resume", sid] + (["--fork-session"] if fork else [])
    try:
        r = subprocess.run(cmd, input=(TELEGRAM_NOTE + text).encode("utf-8"), capture_output=True,
                           cwd=cwd, timeout=MAX_RUN, creationflags=NO_WINDOW)
        out = json.loads(r.stdout.decode("utf-8", errors="replace") or "{}")
        if r.returncode != 0 and not out:
            raise RuntimeError(f"claude stopped (exit code {r.returncode})")
        answer = plain(out.get("result") or "").strip() or "(empty answer)"
        new_sid = out.get("session_id") or sid
        if out.get("is_error"):
            answer = "Error: " + answer
    except subprocess.TimeoutExpired:
        c.react(msg["chat"]["id"], msg["message_id"], "😴")
        c.send(f"⏱️ {label}\nNo answer after {MAX_RUN // 60} min, giving up.")
        return
    except Exception as e:
        c.react(msg["chat"]["id"], msg["message_id"], "😢")
        c.send(f"❌ {label}\nThe background run failed: {e}")
        log(traceback.format_exc())
        return
    finally:
        with LOCK:
            RUNNING.discard(sid)
    emoji, answer = c.lead_emoji(answer)
    if out.get("is_error"):
        emoji = "⚠️"
    c.react(msg["chat"]["id"], msg["message_id"], c.FINAL_REACTION.get(emoji, "👌"))
    sent = c.send(f"{emoji} {label}\n{answer}")
    if new_sid and SESSION_ID.fullmatch(str(new_sid)):
        s = {"session_id": new_sid, "label": label, "cwd": cwd}
        c.write_json(c.SESSIONS / f"{new_sid}.json", s)
        c.write_json(c.MAP / f"{sent['message_id']}.json", s)
    log(f"resumed {label} ({(sid or 'new')[:8]} -> {str(new_sid)[:8]})")


def start_resume(msg, session, text, fork):
    sid = session.get("session_id")
    with LOCK:
        if sid in RUNNING:
            c.send(f"{session.get('label', '?')} is still answering you. "
                   "Send your message again once its answer has arrived.")
            return
        RUNNING.add(sid)
    c.react(msg["chat"]["id"], msg["message_id"], "👨‍💻")
    threading.Thread(target=resume, args=(session, text, fork, msg), daemon=True).start()


def projects_dir():
    p = c.setting("RELAY_PROJECTS_DIR")
    return pathlib.Path(p) if p else None


def list_folders():
    root = projects_dir()
    if not root:
        return []
    try:
        return sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith((".", "_"))),
                      key=lambda d: d.name.lower())
    except Exception:
        return []


def short_name(d):
    # callback_data is limited to 64 bytes: send the name, cut, and match it on tap.
    return d.name.encode("utf-8")[:54].decode("utf-8", "ignore")


def send_folders():
    if not projects_dir():
        c.send("Set RELAY_PROJECTS_DIR in .env to use /folders.")
        return
    ds = list_folders()
    if not ds:
        c.send("No folder found in RELAY_PROJECTS_DIR.")
        return
    btn = [{"text": f"📁 {d.name}", "callback_data": "folder:" + short_name(d)} for d in ds]
    rows = [btn[i:i + 2] for i in range(0, len(btn), 2)]
    c.send("Which folder? Your next request starts a new conversation there.",
           reply_markup={"inline_keyboard": rows})


def pick_folder(cb):
    name = (cb.get("data") or "")[len("folder:"):]
    d = next((x for x in list_folders() if short_name(x) == name), None)
    if d is None:
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Folder not found")
        return
    s = {"session_id": None, "label": d.name, "cwd": str(d)}
    # "New" file: becomes the default target until the first answer replaces it
    # with the real session.
    for f in c.SESSIONS.glob("folder-*.json"):
        f.unlink(missing_ok=True)
    c.write_json(c.SESSIONS / f"folder-{int(time.time())}.json", s)
    c.api("answerCallbackQuery", callback_query_id=cb["id"], text=d.name)
    sent = c.send(f"📁 {d.name}\nWrite your request: it starts a new conversation in this folder.")
    c.write_json(c.MAP / f"{sent['message_id']}.json", s)
    log("folder picked")


def apply_awake():
    # SetThreadExecutionState applies to the calling thread: always call it from the
    # daemon's main thread, which lives as long as the daemon.
    ES_CONTINUOUS, ES_SYSTEM, ES_DISPLAY = 0x80000000, 0x00000001, 0x00000002
    flags = ES_CONTINUOUS | (ES_SYSTEM | ES_DISPLAY if AWAKE.exists() else 0)
    ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))


def toggle_awake():
    if AWAKE.exists():
        AWAKE.unlink(missing_ok=True)
        c.send("😴 Awake mode off. The computer sleeps and locks as usual again.")
    else:
        AWAKE.write_text("on", encoding="utf-8")
        c.send("☀️ Awake mode on: the computer no longer sleeps, the screen stays on and "
               "does not lock by itself. /awake to switch it off.")
    apply_awake()
    log(f"awake {'on' if AWAKE.exists() else 'off'}")


# Sleep warning: a thread checks how long nobody has touched the computer and warns
# you on Telegram a few minutes before Windows goes to sleep, with a button to stay awake.

def warning_minutes():
    try:
        return max(0, int(WARN_FILE.read_text(encoding="utf-8").strip()))
    except Exception:
        return 2


def sleep_delays():
    # Windows sleep timeout in seconds (plugged in / on battery), re-read every 10 min.
    if time.time() - SLEEP_DELAYS["t"] > 600:
        try:
            out = subprocess.run([c.system_tool("powercfg.exe"), "/q", "SCHEME_CURRENT", "SUB_SLEEP",
                                  "STANDBYIDLE"], capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).stdout
            vals = [int(line.split(":")[-1].strip(), 16) for line in out.splitlines()
                    if "0x" in line and "Index" in line]
            if len(vals) >= 2:
                SLEEP_DELAYS.update(ac=vals[0], dc=vals[1])
        except Exception:
            log(traceback.format_exc())
        SLEEP_DELAYS["t"] = time.time()
    return SLEEP_DELAYS


class _LASTINPUT(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


class _POWER(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("Reserved1", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def idle_seconds():
    li = _LASTINPUT(ctypes.sizeof(_LASTINPUT), 0)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li))
    return ((ctypes.windll.kernel32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000


def plugged_in():
    p = _POWER()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(p))
    return p.ACLineStatus != 0


def watch_sleep():
    warned = False
    while True:
        try:
            ahead = warning_minutes() * 60
            d = sleep_delays()
            limit = d["ac"] if plugged_in() else d["dc"]
            idle = idle_seconds()
            if idle < 30:
                warned = False   # someone touched the computer: re-arm
            elif ahead and limit and c.is_on() and not AWAKE.exists() and not warned and idle >= limit - ahead:
                left = max(1, round((limit - idle) / 60))
                c.send(f"😴 The computer goes to sleep in {left} min (nobody is using it). "
                       "While asleep, I can't receive your messages.",
                       reply_markup={"inline_keyboard": [[
                           {"text": "☀️ Keep it awake", "callback_data": "awake:on"}]]})
                warned = True
                log(f"sleep warning ({left} min)")
        except Exception:
            log(traceback.format_exc())
        time.sleep(15)


def set_sleep_warning(text):
    arg = text.split()[1] if len(text.split()) > 1 else ""
    if not (arg.isascii() and arg.isdigit()) or int(arg) > 120:
        n = warning_minutes()
        c.send((f"Sleep warning: {n} min ahead." if n else "Sleep warning off.")
               + "\n/sleepwarn 5 for 5 min, /sleepwarn 0 to switch it off.")
        return
    WARN_FILE.write_text(str(int(arg)), encoding="utf-8")
    c.send(f"⏰ I'll warn you {int(arg)} min before sleep." if int(arg) else "Sleep warning off.")


def offer_close():
    rows = live_sessions()
    if not rows:
        c.send("No open session to close.")
        return
    buttons = [[{"text": f"✖ {s.get('label', '?')}" + (" (background)" if s.get("background") else ""),
                 "callback_data": f"close:{s['session_id']}"}] for s in rows]
    c.send("Which session should I close?", reply_markup={"inline_keyboard": buttons})


def close(cb):
    parts = (cb.get("data") or "").split(":")
    confirmed = parts[0] == "closeok"
    sid = parts[1] if len(parts) > 1 else ""
    if not SESSION_ID.fullmatch(sid):
        return
    s = c.read_json(c.LIVE / f"{sid}.json")
    if not s or not c.session_process_alive(s):
        (c.LIVE / f"{sid}.json").unlink(missing_ok=True)
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Already closed")
        return
    label = s.get("label", "?")
    if not confirmed:
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text=label)
        state = {"working": "It is working: that work will be lost. ",
                 "permission": "It is waiting for your approval on the computer. "}.get(s.get("state"), "")
        code = c.new_confirmation(f"close:{sid}")
        c.send(f"Close {label}? {state}".strip(), reply_markup={"inline_keyboard": [[
            {"text": "✖ Yes, close", "callback_data": f"closeok:{sid}:{code}"},
            {"text": "No", "callback_data": "close-no"}]]})
        return
    if len(parts) != 3 or not c.use_confirmation(parts[2], f"close:{sid}"):
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Expired: use /close again")
        return
    pid = int(s["pid"])
    # The shell that started claude (the terminal tab) goes with it; never the editor
    # or Windows Terminal itself, which hold other tabs.
    parent = None
    try:
        r = subprocess.run([c.POWERSHELL, "-NoProfile", "-Command",
                            f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
                            "$q=Get-CimInstance Win32_Process -Filter \"ProcessId=$($p.ParentProcessId)\";"
                            "\"$($q.ProcessId) $($q.Name)\""],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           creationflags=NO_WINDOW, timeout=30)
        ppid, name = (r.stdout.strip().split(" ", 1) + [""])[:2]
        if name.lower() in ("powershell.exe", "pwsh.exe", "cmd.exe", "bash.exe") and not s.get("background"):
            parent = int(ppid)
    except Exception:
        log(traceback.format_exc())
    if not c.session_process_alive(s):   # gone meanwhile: never kill a newcomer with its id
        parent = None
    else:
        subprocess.run([c.system_tool("taskkill.exe"), "/T", "/F", "/PID", str(pid)],
                       capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if parent:
        subprocess.run([c.system_tool("taskkill.exe"), "/T", "/F", "/PID", str(parent)],
                       capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    (c.LIVE / f"{sid}.json").unlink(missing_ok=True)
    c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Closed")
    c.send(f"✖ {label} closed." + ("" if parent or s.get("background") else
                                   " (the terminal window may stay open, empty)"))
    log(f"closed {label} ({sid[:8]}, pid {pid}, parent {parent})")


def send_terminal_picker(empty_message=False):
    # One button per open terminal: tap = your next messages go there.
    rows = sorted(live_sessions(include_background=False), key=lambda s: -(s.get("since") or 0))
    if not rows:
        if empty_message:
            c.send("No open terminal. /new your request to start one.")
        return
    buttons = [[{"text": f"{ICONS.get(s.get('state', 'idle'), '•')} {s.get('label', '?')}",
                 "callback_data": "term:" + s["session_id"]}] for s in rows]
    c.send("Which terminal do you want to write to?", reply_markup={"inline_keyboard": buttons})


def ask_shutdown():
    code = c.new_confirmation("shutdown")
    buttons = [[{"text": "⏻ Yes, shut down", "callback_data": f"shutdown:yes:{code}"},
                {"text": "No", "callback_data": "shutdown:no"}]]
    c.send("Shut the computer down? Open terminals will be closed.",
           reply_markup={"inline_keyboard": buttons})


def shutdown(cb):
    parts = (cb.get("data") or "").split(":")
    if parts[1:2] != ["yes"]:
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Cancelled")
        c.send("Shutdown cancelled.")
        return
    if len(parts) != 3 or not c.use_confirmation(parts[2], "shutdown"):
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Expired: use /shutdown again")
        return
    c.api("answerCallbackQuery", callback_query_id=cb["id"], text="OK")
    r = subprocess.run([c.system_tool("shutdown.exe"), "/s", "/t", "60", "/c",
                        "Shutdown requested from Telegram"], capture_output=True, text=True)
    if r.returncode == 0:
        c.send("⏻ The computer shuts down in 60 seconds. /cancel to stop it.")
        log("shutdown requested")
    else:
        c.send(f"⚠️ Shutdown failed: {(r.stderr or r.stdout).strip()}")
        log(f"shutdown failed: {r.stderr or r.stdout}")


def answer_question(cb):
    # Button tapped under a multiple-choice question: the answer goes to the waiting hook.
    msg = cb.get("message") or {}
    try:
        q = json.loads((c.QUESTIONS / f"{int(msg.get('message_id'))}.json").read_text(encoding="utf-8"))
        _, i, j = cb["data"].split(":")
        choice = q["options"][int(j)]
    except Exception:
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Question expired")
        return
    path = c.ANSWERS / f"{q['session_id']}.json"
    answers = c.read_json(path) or {}
    answers[str(int(i))] = choice
    c.write_json(path, answers)
    c.api("answerCallbackQuery", callback_query_id=cb["id"], text=choice[:190])
    try:  # removes the buttons and keeps a trace of the choice
        c.api("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
              text=(msg.get("text") or "")[:3900] + f"\n\n-> {choice}")
    except Exception:
        pass
    log(f"button tapped ({q['session_id'][:8]})")


def from_owner(update):
    # Only the owner, and only in their private chat with the bot.
    owner = c.owner_id()
    chat = (update.get("message") or update).get("chat") or {}
    return str(update.get("from", {}).get("id")) == owner and str(chat.get("id", owner)) == owner


def on_button(cb):
    if not from_owner(cb):
        return
    data = cb.get("data") or ""
    if data.startswith("shutdown:"):
        shutdown(cb)
        return
    if data == "close-no":
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Cancelled")
        return
    if data.startswith(("close:", "closeok:")):
        close(cb)
        return
    if data == "awake:on":
        # Runs on the main thread: awake mode sticks there (see apply_awake).
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Kept awake")
        if not AWAKE.exists():
            toggle_awake()
        return
    if data.startswith("folder:"):
        pick_folder(cb)
        return
    if data.startswith("ans:"):
        answer_question(cb)
        return
    if not data.startswith("term:"):
        return
    sid = data[len("term:"):]
    if not SESSION_ID.fullmatch(sid):
        return
    live = c.read_json(c.LIVE / f"{sid}.json")
    if not live:
        c.api("answerCallbackQuery", callback_query_id=cb["id"], text="Terminal closed")
        return
    s = {"session_id": sid, "label": live.get("label", "?"), "cwd": live.get("cwd", "")}
    c.write_json(c.SESSIONS / f"{sid}.json", s)  # becomes "the last one": default target
    c.api("answerCallbackQuery", callback_query_id=cb["id"], text=s["label"])
    sent = c.send(f"🎯 {s['label']}\nWrite your message, it goes to this terminal.")
    c.write_json(c.MAP / f"{sent['message_id']}.json", s)
    log(f"target picked ({sid[:8]})")


def prune_images():
    for f in IMAGES.glob("*"):
        try:
            if time.time() - f.stat().st_mtime > KEEP_IMAGES:
                f.unlink(missing_ok=True)
        except Exception:
            pass


def file_path_of(file_id):
    return c.api("getFile", file_id=file_id)["file_path"]


def download(file_path, dest):
    url = f"https://api.telegram.org/file/bot{c.token()}/{file_path}"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read(MAX_FILE + 1)
    except Exception as e:  # never log the URL: it contains the token
        raise RuntimeError(f"download failed ({type(e).__name__})") from None
    if len(data) > MAX_FILE:
        raise RuntimeError("file too large")
    dest.write_bytes(data)


def fetch_image(msg):
    # Photo (compressed by Telegram) or image sent as a file: downloaded to
    # state/images, returns its path. None if it is not an image.
    if msg.get("photo"):
        f = max(msg["photo"], key=lambda p: p.get("file_size", 0))
        ext = ".jpg"
    elif str(msg.get("document", {}).get("mime_type", "")).startswith("image/"):
        f = msg["document"]
        ext = pathlib.Path(f.get("file_name") or "image.png").suffix.lower() or ".png"
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            return None
    else:
        return None
    if f.get("file_size", 0) > MAX_FILE:
        return None
    try:
        IMAGES.mkdir(parents=True, exist_ok=True)
        dest = IMAGES / f"{time.strftime('%Y%m%d-%H%M%S')}_{int(msg['message_id'])}{ext}"
        download(file_path_of(f["file_id"]), dest)
        log(f"image received: {dest.name}")
        return str(dest)
    except Exception as e:
        log(f"image failed: {e}")
        return None


def run_whisper(dest, limit=None):
    # Whisper in its own process, killed with its whole tree if it runs too long
    # (the venv launcher starts a second python: a plain kill left the child running).
    limit = limit or int(c.setting("WHISPER_TIMEOUT", "120"))
    p = subprocess.Popen([str(WHISPER_PY), str(TRANSCRIBE), str(dest)], stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    try:
        out, err = p.communicate(timeout=limit)
        return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        subprocess.run([c.system_tool("taskkill.exe"), "/T", "/F", "/PID", str(p.pid)],
                       capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        try:
            p.communicate(timeout=10)
        except Exception:
            pass
        return -1, "", f"stuck for more than {limit} s, killed"


def voice_worker():
    # Voice notes go through this separate thread, in order: a slow or stuck
    # transcription never holds up text, images or commands.
    while True:
        msg = VOICE_QUEUE.get()
        try:
            handle(msg)
        except Exception:
            log(traceback.format_exc())


def transcribe_voice(msg):
    # Voice (or audio) message: downloaded from Telegram, transcribed on this computer
    # by Whisper, then the file is deleted.
    # Returns the text; "" if nothing was understood; False if already answered
    # (no Whisper, too big); None if it is not a voice note.
    f = msg.get("voice") or msg.get("audio")
    if not f:
        return None
    if not WHISPER_PY.exists():
        c.send("Voice notes need the optional local Whisper setup (see the README).")
        return False
    if f.get("file_size", 0) > MAX_FILE:
        c.send("Voice note too long: 20 MB maximum.")
        return False
    dest = None
    try:
        c.react(msg["chat"]["id"], msg["message_id"], "✍")
        VOICE_DIR.mkdir(parents=True, exist_ok=True)
        path = file_path_of(f["file_id"])
        ext = pathlib.Path(path).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
            ext = ".ogg"
        dest = VOICE_DIR / f"{int(msg['message_id'])}{ext}"
        download(path, dest)
        # stdin=DEVNULL: the daemon has no console after typing into a terminal
        # (FreeConsole in inject.py), an inherited handle would be invalid.
        text = ""
        for attempt in (1, 2):  # a stuck transcription is killed and retried once
            code, out, err = run_whisper(dest)
            text = out.strip()
            if code == 0:
                break
            log(f"transcription attempt {attempt}: code {code} {err[-300:]}")
        log(f"voice note transcribed ({f.get('duration', '?')} s, {len(text)} chars)")
        return text
    except Exception as e:
        log(f"voice note failed: {e}")
        return ""
    finally:
        if dest:
            dest.unlink(missing_ok=True)


def handle_command(msg, text):
    """Runs a bot command. Returns False if the text is not a command."""
    cmd = text.split()[0].lower().split("@")[0]
    if cmd in ("/on", "/start"):
        c.ON_FLAG.write_text("on", encoding="utf-8")
        log("relay on (/on)")
        c.send("Relay on. Sessions will message you when they finish or need you.")
        send_terminal_picker()
    elif cmd == "/off":
        c.ON_FLAG.unlink(missing_ok=True)
        for f in c.ONE_OFF.glob("*"):
            f.unlink(missing_ok=True)
        log("relay off (/off)")
        c.send("Relay off. Sessions that were waiting for you are back on the computer.")
    elif cmd == "/status":
        c.send(status_text())
        send_terminal_picker()
    elif cmd == "/shutdown":
        ask_shutdown()
    elif cmd == "/cancel":
        r = subprocess.run([c.system_tool("shutdown.exe"), "/a"], capture_output=True, text=True)
        c.send("Shutdown cancelled." if r.returncode == 0 else "No shutdown pending.")
    elif cmd in ("/terminals", "/t"):
        send_terminal_picker(empty_message=True)
    elif cmd in ("/folders", "/f"):
        send_folders()
    elif cmd == "/close":
        offer_close()
    elif cmd == "/sleepwarn":
        set_sleep_warning(text)
    elif cmd == "/awake":
        toggle_awake()
    elif cmd == "/new":
        request = text[len(text.split()[0]):].strip()
        if not request:
            c.send("Write your request after /new, for example: /new summarise today's commits")
        else:
            start_resume(msg, {"session_id": None, "label": "Home", "cwd": str(c.home_dir())},
                         request, fork=False)
    else:
        return False
    return True


def handle(msg):
    if not from_owner(msg):
        return  # unknown sender: ignored, no answer
    if msg.get("forward_origin") or msg.get("forward_date"):
        # Someone else's words must never reach Claude as your instructions.
        c.send("I don't pass on forwarded messages. Copy the part you want into your own message.")
        return
    text = (msg.get("text") or msg.get("caption") or "").strip()
    voice = transcribe_voice(msg)
    if voice is False:
        return
    if voice is not None:
        if not voice:
            c.react(msg["chat"]["id"], msg["message_id"], "🤷")
            c.send("I couldn't understand that voice note, can you try again?")
            return
        # The transcription is not echoed back to the chat: it only goes to Claude.
        text = f"[Voice note, transcribed: a few words may be wrong] {voice}"
    image = None if voice is not None else fetch_image(msg)
    if image:
        note = f"[Image sent by the user on Telegram, saved here: {image} (open it with the Read tool)]"
        text = f"{text}\n{note}" if text else note
    elif voice is None and (msg.get("photo") or msg.get("document") or msg.get("video")):
        c.send("I couldn't fetch that file: I accept text, voice notes and images.")
        return
    if not text:
        c.send("I only pass on text, voice notes and images for now.")
        return
    if text.startswith("/") and handle_command(msg, text):
        return

    session = None
    reply = msg.get("reply_to_message")
    if reply:
        session = c.read_json(c.MAP / f"{int(reply['message_id'])}.json")
    if session is None:
        session = c.latest_session()
    if session is None:
        # No known session: new conversation in the home folder.
        session = {"session_id": None, "label": "Home", "cwd": str(c.home_dir())}
    sid = session.get("session_id")
    if sid and not SESSION_ID.fullmatch(str(sid)):
        return
    live_path = c.LIVE / f"{sid}.json"
    live = (c.read_json(live_path) or {}) if sid else {}
    is_open = bool(live) and not live.get("background") and c.session_process_alive(live)
    delay = time.time() - (msg.get("date") or time.time())
    if delay > 20:
        log(f"message received {int(delay)} s after it was sent (network or computer asleep)")
    if is_open and live.get("state") in ("done", "idle"):
        # Idle terminal: type the message into it, as on the keyboard. The answer comes
        # back through the Stop hook. Re-read the state right before typing: a prompt
        # that has just opened would take the keystrokes (Enter would confirm it).
        latest = c.read_json(live_path) or {}
        if latest.get("state") in ("done", "idle") and c.session_process_alive(latest):
            error = inject.type_into(latest["pid"], text)
            if error is None:
                c.track(sid, msg, "✍")
                if not c.is_on():
                    # Relay off: only this terminal answers you (for this exchange),
                    # the others stay quiet.
                    (c.ONE_OFF / sid).write_text("1", encoding="utf-8")
                log(f"typed into {sid[:8]}")
                return
            log(f"could not type into {sid[:8]}: {error}")
        live = latest or live
    if is_open and live.get("state") in ("waiting", "working", "permission", "question"):
        # The terminal is waiting for you, or will read the message when its current
        # step ends. Never typed: a prompt could open at any moment while it works.
        c.post_to_inbox(sid, msg["message_id"], text)
        c.track(sid, msg, "👀")
        if not c.is_on():
            (c.ONE_OFF / sid).write_text("1", encoding="utf-8")  # so its Stop hook reads it
        state = live.get("state")
        if state == "permission":
            c.send(f"{session['label']} is waiting for your approval on the computer: "
                   "your message will be read after that.")
        elif state == "question":
            c.send(f"{session['label']} is waiting for a multiple-choice answer on the computer "
                   "(asked while the relay was off): your message will be read after that.")
        elif state == "working":
            c.send(f"{session['label']} is still working: your message will be read when its task ends.")
        log(f"delivered to {sid[:8]} ({state})")
        return
    # Nobody is listening: resume the conversation in the background. If the terminal
    # is still open, start from a copy so its history doesn't get tangled.
    # Not identified (pid unknown) but recorded: it may still be open, so fork too.
    start_resume(msg, session, text, fork=bool(live))


def main():
    if "--stop" in sys.argv:
        stop_running_daemon()
        return
    _lock = single_instance()  # keep the reference: the lock lasts as long as the socket
    c.token(), c.owner_id()    # fail fast if .env is incomplete
    ident = c.process_identity(os.getpid())
    c.write_json(PID_FILE, {"pid": os.getpid(), "created": ident[1] if ident else None})
    log("start")
    IMAGES.mkdir(parents=True, exist_ok=True)
    apply_awake()   # awake mode survives a daemon restart
    threading.Thread(target=watch_sleep, daemon=True).start()
    threading.Thread(target=voice_worker, daemon=True).start()
    offset = None
    last_prune = 0
    while True:
        try:
            if time.time() - last_prune > 3600:
                prune_images()
                last_prune = time.time()
            params = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            for u in c.api("getUpdates", http_timeout=70, **params):
                offset = u["update_id"] + 1
                try:
                    if "message" in u and (u["message"].get("voice") or u["message"].get("audio")):
                        VOICE_QUEUE.put(u["message"])
                    elif "message" in u:
                        handle(u["message"])
                    elif "callback_query" in u:
                        on_button(u["callback_query"])
                except Exception:
                    log(traceback.format_exc())
        except Exception as e:
            log(f"loop error: {e}")
            time.sleep(10)


if __name__ == "__main__":
    main()
