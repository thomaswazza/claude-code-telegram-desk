"""Claude Code hook, called by every session.

    hook.py start    session opened: recorded for /status
    hook.py prompt   prompt submitted: session marked as working
    hook.py stop     end of a reply: sends it to Telegram, then waits for your answer
    hook.py notify   permission prompt: tells you the computer is waiting for you
    hook.py ask      AskUserQuestion: sends the question with buttons, waits for your pick
    hook.py asked    AskUserQuestion answered on the computer
    hook.py perm     permission dialog shown
    hook.py end      session closed

Does nothing on Telegram when the relay is off (/off) or when the session runs
in the background (claude -p, scheduled tasks).
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as c  # noqa: E402

MAX_WAIT = 30 * 60  # after this, the session stops waiting for Telegram
STEP = 1
DEADLINE = time.time() + MAX_WAIT  # counted from hook start, so the hook ends before its timeout


def last_text(data):
    t = data.get("last_assistant_message")
    if isinstance(t, str) and t.strip():
        return t.strip()
    try:
        with open(data["transcript_path"], encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        return ""
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("type") != "assistant":
            continue
        parts = [b.get("text", "") for b in e.get("message", {}).get("content", [])
                 if isinstance(b, dict) and b.get("type") == "text"]
        if any(p.strip() for p in parts):
            return "\n".join(parts).strip()
    return ""


def plain(text):
    # Strips Markdown, which Telegram would show as raw characters.
    out = []
    in_code = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or re.fullmatch(r"\|?[\s:\-|]+\|?", s or "x"):
            continue  # code blocks and table separators
        s = re.sub(r"^#+\s*", "", s)
        s = re.sub(r"^[-*]\s+", "• ", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        s = s.replace("**", "").replace("__", "").replace("`", "")
        if s.startswith("|"):
            s = " · ".join(x.strip() for x in s.strip("|").split("|") if x.strip())
        out.append(s)
    return "\n".join(out)


def summary(text, limit=280):
    # First paragraph: by convention, that is the result.
    paras = [p.strip() for p in plain(text).split("\n\n") if p.strip()]
    if not paras:
        return ""
    s = paras[0].replace("\n", " ")
    if len(s) <= limit:
        return s
    cut = s[:limit]
    end = max(cut.rfind(". "), cut.rfind(": "), cut.rfind("? "))
    return (cut[: end + 1] if end > limit // 2 else cut.rsplit(" ", 1)[0]) + " …"


def remember(data, label, msg_id):
    s = {"session_id": data["session_id"], "label": label, "cwd": data.get("cwd", "")}
    c.write_json(c.SESSIONS / f"{data['session_id']}.json", s)
    c.write_json(c.MAP / f"{msg_id}.json", s)


def typed_in_terminal(transcript, since):
    # A message typed while we wait is queued by Claude Code, which writes it
    # to the transcript ("queue-operation", "enqueue").
    if not transcript or since is None:
        return False
    try:
        with open(transcript, "rb") as f:
            f.seek(since)
            new = f.read()
    except Exception:
        return False
    return b'"queue-operation"' in new and b'"enqueue"' in new


def file_size(path):
    try:
        return os.path.getsize(path)
    except Exception:
        return None


def stop(data):
    sid = data["session_id"]
    label = c.label_for(data.get("cwd"))
    emoji, rest = c.lead_emoji(plain(last_text(data)))
    if c.in_progress(sid):
        # The reply to your message is ready: final reaction on your message.
        c.advance(sid, c.FINAL_REACTION.get(emoji, "👌"), done=True)
    pending = c.take_inbox(sid)  # written while the session was working
    if pending is None:
        text = summary(rest) or "Done."
        sent = c.send(f"{emoji} {label}\n{text}")
        remember(data, label, sent["message_id"])
        transcript = data.get("transcript_path")
        seen = file_size(transcript)
        while time.time() < DEADLINE:
            if not c.is_on(sid):
                return False  # relay off: hand control back to the computer
            pending = c.take_inbox(sid)
            if pending:
                break
            if typed_in_terminal(transcript, seen):
                (c.ONE_OFF / sid).unlink(missing_ok=True)
                return False  # you typed in the terminal: the keyboard wins
            time.sleep(STEP)
        if not pending:
            (c.ONE_OFF / sid).unlink(missing_ok=True)  # exchange over, no answer
    if pending:
        c.advance(sid, "👨‍💻")
        print(json.dumps({
            "decision": "block",
            "reason": "Message from the user, received on Telegram. They are away from the "
                      "computer and will only read the first sentence of your reply on their "
                      "phone. Start with the result in one short sentence, no formatting. "
                      + c.STATUS_EMOJI_RULE + "\n\n" + pending,
        }, ensure_ascii=False))
        return True
    return False


def ask(data):
    # Multiple-choice question (AskUserQuestion) while the relay is on: instead of
    # blocking the terminal on the picker, send it to Telegram with one button per
    # option, wait for your answer, then hand it back to Claude by denying the tool
    # (the deny reason carries your answers). None = show the normal picker.
    sid = data["session_id"]
    label = c.label_for(data.get("cwd"))
    questions = (data.get("tool_input") or {}).get("questions") or []
    if not questions:
        return None
    answers_path = c.ANSWERS / f"{sid}.json"
    answers_path.unlink(missing_ok=True)
    # Messages sent while the session was working are not the answer: keep them aside.
    earlier = c.take_inbox(sid)
    expected = []
    for i, q in enumerate(questions):
        opts = q.get("options") or []
        lines = [f"❓ {label}" + (f" ({i + 1}/{len(questions)})" if len(questions) > 1 else ""),
                 q.get("question", "")]
        for j, o in enumerate(opts):
            d = (o.get("description") or "").strip()
            lines.append(f"{j + 1}. {o.get('label', '')}" + (f": {d}" if d else ""))
        if q.get("multiSelect"):
            lines.append("Several choices allowed: reply with the numbers (e.g. 1 3) or in words.")
            markup = {}
        else:
            lines.append("Tap a button, or reply in words.")
            markup = {"reply_markup": {"inline_keyboard": [
                [{"text": f"{j + 1}. {o.get('label', '')}"[:60], "callback_data": f"ans:{i}:{j}"}]
                for j, o in enumerate(opts)]}}
            expected.append(i)
        sent = c.send("\n".join(lines), **markup)
        remember(data, label, sent["message_id"])
        c.write_json(c.QUESTIONS / f"{sent['message_id']}.json",
                     {"session_id": sid, "index": i, "question": q.get("question", ""),
                      "options": [o.get("label", "") for o in opts]})
    multi = any(q.get("multiSelect") for q in questions)
    transcript = data.get("transcript_path")
    seen = file_size(transcript)
    text = buttons = None

    def give_up():
        answers_path.unlink(missing_ok=True)
        if earlier:  # back in the inbox, for the Stop hook
            c.post_to_inbox(sid, 0, earlier)
        for f in c.QUESTIONS.glob("*.json"):
            try:
                q = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if q.get("session_id") == sid:
                try:
                    # Replacing the text also removes the buttons.
                    c.api("editMessageText", chat_id=c.owner_id(), message_id=f.stem,
                          text=f"☑️ {label}\nAnswered on the computer: {q.get('question', '')}"[:4000])
                except Exception:
                    pass
                f.unlink(missing_ok=True)
        return None

    while time.time() < DEADLINE:
        if not c.is_on(sid):
            return give_up()
        text = c.take_inbox(sid)
        try:
            buttons = json.loads(answers_path.read_text(encoding="utf-8"))
        except Exception:
            buttons = {}
        if text or (buttons and not multi and all(str(i) in buttons for i in expected)):
            break
        if typed_in_terminal(transcript, seen):
            return give_up()  # you are at the computer: show the normal picker
        time.sleep(STEP)
    else:
        return give_up()
    answers_path.unlink(missing_ok=True)
    for f in c.QUESTIONS.glob("*.json"):
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("session_id") == sid:
                f.unlink(missing_ok=True)
        except Exception:
            pass
    c.advance(sid, "👨‍💻")
    lines = []
    for i, q in enumerate(questions):
        if str(i) in (buttons or {}):
            lines.append(f"\"{q.get('question', '')}\" -> {buttons[str(i)]}")
    if text:
        recap = " | ".join(
            f"\"{q.get('question', '')}\": " + ", ".join(
                f"{j + 1}. {o.get('label', '')}" for j, o in enumerate(q.get("options") or []))
            for q in questions)
        lines.append(f"Written answer (numbers refer to the options: {recap}): {text}")
    if earlier:
        lines.append(f"Also, messages the user sent earlier, while you were working: {earlier}")
    return ("The user is driving this session from Telegram and cannot tick boxes: the "
            "question was sent there and here is their answer. Continue directly with it, "
            "do not ask again with this tool. They will only read the first sentence of your "
            "reply on their phone: start with the result, no formatting. "
            + c.STATUS_EMOJI_RULE + "\n\n" + "\n".join(lines))


def notify(data):
    label = c.label_for(data.get("cwd"))
    what = summary(data.get("message") or "", 150)
    sent = c.send(f"⚠️ {label}\nWaiting for your approval on the computer." + (f"\n{what}" if what else ""))
    remember(data, label, sent["message_id"])


def claude_proc():
    # (pid, command line) of the claude.exe process running this session (Windows).
    ps = ("$id=" + str(os.getppid()) + ";for($i=0;$i -lt 6;$i++){"
          "$p=Get-CimInstance Win32_Process -Filter \"ProcessId=$id\";if(-not $p){break};"
          "if($p.Name -eq 'claude.exe'){\"$($p.ProcessId)|$($p.CommandLine)\";break};$id=$p.ParentProcessId}")
    try:
        out = subprocess.run([c.POWERSHELL, "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=15).stdout.strip()
        pid, cmd = out.split("|", 1)
        return int(pid), cmd
    except Exception:
        return None, ""


def update_live(data, **fields):
    # State of each session, for /status. Written even when the relay is off (local files only).
    path = c.LIVE / f"{data['session_id']}.json"
    try:
        live = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pid, cmd = claude_proc()
        ident = c.process_identity(pid)
        live = {"session_id": data["session_id"], "pid": pid,
                "created": ident[1] if ident else None,
                "background": any(f in f" {cmd} " for f in (" -p ", " --print ", "--output-format"))}
    live.update(label=c.label_for(data.get("cwd")), cwd=data.get("cwd", ""), **fields)
    c.write_json(path, live)
    return live


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # Read stdin as UTF-8: on Windows it defaults to cp1252 and breaks accents.
    data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig", errors="replace") or "{}")
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    sid = data.get("session_id")
    if not sid or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", str(sid)):
        return  # session ids are used in file names: refuse anything unexpected
    try:
        if event == "end":
            (c.LIVE / f"{sid}.json").unlink(missing_ok=True)
            return
        if event == "start":
            update_live(data, state="idle", since=time.time())
            return
        if event == "prompt":
            if (c.TRACKING / f"{sid}.json").exists() and not c.in_progress(sid):
                c.advance(sid, "👨‍💻")  # your message typed into the terminal has started
            update_live(data, state="working", since=time.time(),
                        prompt=summary(data.get("prompt") or "", 90))
            return
        on = c.is_on(sid)
        if event == "ask":
            live = update_live(data, state="waiting" if on else "question", since=time.time())
            if not on or live.get("background"):
                return  # normal picker; the daemon will never type into it
            answer = ask(data)
            if answer is None:
                update_live(data, state="question", since=time.time())
                return
            update_live(data, state="working", since=time.time(), prompt="answer from Telegram")
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": answer}}, ensure_ascii=False))
            return
        if event == "asked":
            update_live(data, state="working", since=time.time())
            return
        if event == "perm":
            # Permission dialog on screen: the daemon must never type into it.
            update_live(data, state="permission", since=time.time())
            return
        if event == "stop":
            live = update_live(data, state="waiting" if on else "done", since=time.time(),
                               summary=summary(last_text(data)))
        else:
            live = update_live(data, state="permission", since=time.time())
        if not on or live.get("background"):
            return
        if event != "stop":
            notify(data)
        elif stop(data):
            update_live(data, state="working", since=time.time(), prompt="answer from Telegram")
        else:
            update_live(data, state="done", since=time.time())
    except Exception as e:
        print(f"telegram relay: {e}", file=sys.stderr)
        if event in ("stop", "ask"):
            try:  # don't leave the session shown as waiting for an answer that can't come
                update_live(data, state="done", since=time.time())
            except Exception:
                pass


if __name__ == "__main__":
    main()
