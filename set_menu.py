"""Sets the bot's command menu (the "Menu" button in Telegram). Run once after setup."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import common as c  # noqa: E402

# A menu scoped to private chats would hide this one: remove it.
c.api("deleteMyCommands", scope={"type": "all_private_chats"})
c.api("setMyCommands", commands=[
    {"command": "on", "description": "Switch on: sessions message you"},
    {"command": "off", "description": "Switch off: back to the computer"},
    {"command": "status", "description": "State of every session"},
    {"command": "terminals", "description": "Pick the terminal to write to"},
    {"command": "new", "description": "New conversation: /new your request"},
    {"command": "folders", "description": "New conversation in a chosen folder"},
    {"command": "awake", "description": "Keep the computer awake (toggle)"},
    {"command": "sleepwarn", "description": "Warn N min before sleep: /sleepwarn 2"},
    {"command": "close", "description": "Close a session (asks first)"},
    {"command": "shutdown", "description": "Shut the computer down (asks first)"},
    {"command": "cancel", "description": "Cancel a pending shutdown"},
])
print("menu set:", ", ".join("/" + x["command"] for x in c.api("getMyCommands")))
