r"""Prints the "hooks" block to merge into your Claude Code settings
(%USERPROFILE%\.claude\settings.json), with the right path to hook.py.

Prints only: it never edits your settings. Merge it by hand.
"""
import json
import pathlib
import sys

hook = pathlib.Path(__file__).resolve().parent / "hook.py"
python = pathlib.Path(sys.executable)


def entry(event, timeout):
    return {"type": "command", "command": f'"{python.as_posix()}" "{hook.as_posix()}" {event}',
            "timeout": timeout}


LONG = 1920  # the Stop and AskUserQuestion hooks wait up to 30 min (hook.MAX_WAIT) + margin
hooks = {
    "SessionStart": [{"matcher": "", "hooks": [entry("start", 30)]}],
    "UserPromptSubmit": [{"matcher": "", "hooks": [entry("prompt", 30)]}],
    "Stop": [{"matcher": "", "hooks": [entry("stop", LONG)]}],
    "Notification": [{"matcher": "permission_prompt|elicitation_dialog", "hooks": [entry("notify", 30)]}],
    "PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [entry("ask", LONG)]}],
    "PostToolUse": [{"matcher": "AskUserQuestion", "hooks": [entry("asked", 30)]}],
    "PermissionRequest": [{"matcher": "", "hooks": [entry("perm", 30)]}],
    "SessionEnd": [{"matcher": "", "hooks": [entry("end", 15)]}],
}
print(json.dumps({"hooks": hooks}, indent=2))
