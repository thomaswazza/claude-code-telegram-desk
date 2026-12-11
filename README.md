# claude-code-telegram-desk

Run several Claude Code sessions, walk away, answer them all from one Telegram chat.

Each terminal pings you when it's done or stuck. Your reply goes to that exact session. Your own bot, plain Python, nothing hosted.

> **Windows only** for now: typing into terminals and the sleep and lock controls use Windows APIs.

![A session finishes, the phone gets the answer, the reply goes back into that terminal, a question from another session becomes buttons](docs/demo.gif)

<sub>Animated illustration of the flow, made in code: [docs/demo.html](docs/demo.html).</sub>

## Why I built this

I wanted to reach my computer and my coding sessions when I'm not in front of it. On the train, in a queue, on the sofa: see what each session is doing, answer it, start a new one.

A nice bonus: sending Claude Code something other than text gets easy. A screenshot of a bug, a photo of a whiteboard, a voice note when typing is too slow: I drop it in the chat, like I would with a friend, and the right session gets it.

**Side effect, you've been warned.** Now that my sessions fit in my pocket, I feel a little guilty when none of them is running. Leaving the house without launching something feels wrong. Nobody is forcing me, of course. The bot doesn't judge you. You might.

## What it does

- **One chat for every session.** Each open Claude Code terminal reports to the same bot, labelled with its folder name. Reply to a message to answer that session. A plain message goes to the last session that wrote to you.
- **Answers where you left off.** An idle terminal gets your message typed in, as if you were at the keyboard. A session waiting at the end of a reply reads it directly. A busy one reads it when its current task ends.
- **Picks up closed conversations.** If the terminal is gone, the relay resumes the conversation in the background (`claude -p --resume`) and sends you the answer.
- **Multiple-choice questions become buttons.** When Claude asks a question with options (AskUserQuestion), you get one button per option.
- **Permission prompts ping you.** You are told a session is waiting for your approval on the computer. The relay never approves anything for you.
- **Voice notes (optional).** Transcribed on your own computer with Whisper.
- **Images.** Send a photo or a screenshot: Claude can open it.
- **Computer controls.** `/status`, `/close` a session, keep the computer `/awake`, get a warning before it sleeps, `/shutdown` (with confirmation).
- **Your keyboard always wins.** Type in the terminal while it waits for Telegram, and it gives the terminal back to you.

The core is plain Python, **standard library only**. Voice notes are the only optional extra (`faster-whisper`).

### vs. the official Telegram channel

Anthropic's [Telegram channel plugin](https://code.claude.com/docs/en/channels) pushes Telegram messages into a session you start with `--channels`, on any OS. If that's all you need, use it.

This relay is for running several terminals at once on Windows: one chat for all of them, replies typed into terminals you already have open, questions as buttons, local voice notes, and sleep, lock and shutdown controls.

## How it works

```
Telegram  <-->  relay_daemon.py   (one process, polls your bot)
                     |  state/    (small JSON files)
Claude Code hooks -> hook.py      (one short call per event, in every session)
```

- `hook.py` runs on Claude Code [hooks](https://code.claude.com/docs/en/hooks): session start and end, prompt, end of reply, permission prompt, AskUserQuestion. It sends the first paragraph of each reply to Telegram.
- `relay_daemon.py` is the only process that reads the bot. It routes each of your messages to the right session.
- The two talk through files in `state/`, next to the scripts.

**What changes in your sessions when the relay is on:**
- At the end of each reply, the session waits (up to 30 min) for your answer from the phone. Typing in the terminal ends the wait within a second.
- Claude is asked to open each reply with a status emoji (✅ done, ❓ needs you, ⚠️ problem, 💡 idea) so you can triage from the lock screen.
- Multiple-choice questions go to Telegram instead of the terminal.

`/off` turns all of this off. Sessions run exactly as usual.

## Setup

You need Windows 10 or 11, Python 3.10+, and [Claude Code](https://code.claude.com/docs/en) with its native `claude.exe` (native installer or npm), signed in.

If `python` opens the Microsoft Store, use `py` instead of `python` and `pyw` instead of `pythonw` below.

1. **Create a bot.** In Telegram, talk to [@BotFather](https://t.me/BotFather), send `/newbot`, keep the token.
2. **Find your user id.** Ask [@userinfobot](https://t.me/userinfobot). It is a number.
3. **Configure.** Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN` and `TELEGRAM_OWNER_ID`.
4. **Set the bot menu.** `python set_menu.py`
5. **Add the hooks.** `python print_hooks.py` prints a `hooks` block with the full paths for your machine (see `hooks.example.json` for what it looks like). Merge it by hand into `%USERPROFILE%\.claude\settings.json`, keeping any hooks you already have. Run it with the same Python that will run the hooks: it writes that interpreter's path. The script only prints. It never edits your settings.
6. **Start the relay.** `pythonw relay_daemon.py` (no window). To start it at sign-in, put a shortcut to that command in `shell:startup`, or create a Task Scheduler task "At log on".
7. **Switch it on.** Send `/on` to your bot.
8. **Check it works.** Open a Claude Code session and send `/status`: you should see it, labelled with its folder. Ask Claude something and walk away: the answer arrives on your phone.

To stop the relay: `python relay_daemon.py --stop`.

### Optional: voice notes

```
python -m venv whisper-venv
whisper-venv\Scripts\python -m pip install -r requirements-voice.txt
whisper-venv\Scripts\python transcribe.py --download
```

The last command downloads the Whisper model once (about 1.6 GB) from Hugging Face. After that, transcription runs offline. With an NVIDIA GPU it uses CUDA, otherwise the CPU (slower). Restart the relay afterwards.

### Uninstall

1. `python relay_daemon.py --stop`
2. Remove the hooks block from `%USERPROFILE%\.claude\settings.json`.
3. Delete the startup shortcut or the Task Scheduler task.
4. Delete the folder.
5. Revoke the token in @BotFather (`/revoke`).

## Commands

| Command | What it does |
|---|---|
| `/on` | Sessions message you when they finish or need you |
| `/off` | Back to the computer: waiting sessions hand control back |
| `/status` | State of every open session |
| `/terminals` | Pick the terminal your next messages go to |
| `/new <request>` | New conversation in your home folder, in the background |
| `/folders` | New conversation in one of the folders of `RELAY_PROJECTS_DIR` |
| `/awake` | Keep the computer awake, no auto-lock (toggle) |
| `/sleepwarn <min>` | Warn you N minutes before the computer sleeps (0 = off) |
| `/close` | Close a session (asks for confirmation) |
| `/shutdown` | Shut the computer down in 60 s (asks for confirmation) |
| `/cancel` | Cancel a pending shutdown |

When the relay is off, you can still write to a terminal: only that one answers you, for that exchange.

**Getting files back.** `send_file.py` sends a file to your chat as a document. To let Claude use it, add a line like this to your `CLAUDE.md`:

```
To send me a file on Telegram, run: python C:\path\to\send_file.py "<file>"
```

## Security: read this before installing

This tool lets a Telegram account send instructions to Claude Code on your computer. Treat it like remote access.

- **Your Telegram account is the key.** Every message and button is checked against `TELEGRAM_OWNER_ID`, in your private chat with the bot. Anything else is ignored silently. Forwarded messages are refused, so someone else's words never reach Claude as your instructions. Turn on Telegram's two-step verification.
- **An open terminal is a full terminal.** A message typed into an open session behaves exactly as if you typed it at the keyboard: a line starting with `!` runs a shell command, a `/` line runs a slash command. Whoever controls your Telegram account controls your computer.
- **Background runs and permissions.** When a conversation is resumed in the background, nobody can approve a prompt. With `RELAY_PERMISSION_MODE=default`, anything not already allowed by your Claude Code settings is refused. Your existing allow rules still apply. Other modes (such as `acceptEdits` or `auto`) let background runs do more without asking: only switch if you understand what Claude Code may then do on your computer from a phone message.
- **Typing is careful, not magic.** The relay only types into idle terminals, and checks their state again just before typing. It verifies that the process is still the same `claude.exe` (not another program that got its process id). In other states your message waits in a file until the session reads it. A permission prompt that opens in the same instant could still receive the keystrokes.
- **Confirmations are one-time.** The "Yes" buttons of `/shutdown` and `/close` carry a one-time code that expires after 5 minutes.
- **Keep the token secret.** It lives only in `.env`, which is git-ignored and never printed in logs or errors. If it leaks, revoke it in @BotFather.
- **What goes to Telegram.** The first paragraph of each reply, folder names, your messages, voice notes and images, and any file sent with `send_file.py`. Bot chats are not end-to-end encrypted. A session that has been tricked by content it read (a web page, a file) could use `send_file.py` to send you a file it should not. Leave `send_file.py` out of your `CLAUDE.md` if that worries you.
- **What stays local.** Voice notes are transcribed on your computer, then deleted. Images are kept in `state/images` for 7 days so Claude can open them. `state/daemon.log` records events, not message contents.
- **What it runs.** `claude.exe`, and Windows' own tools by full path: `powershell` (to find a session's process, and its terminal for `/close`), `taskkill` (`/close`, `--stop`, stuck transcriptions), `shutdown` (`/shutdown`, `/cancel`), `powercfg` (to read your sleep timeout). If you set up voice notes, the Whisper Python (`WHISPER_PYTHON`). No telemetry. No network calls other than `api.telegram.org`, plus Hugging Face once if you download the Whisper model.

Found a security problem? See [SECURITY.md](SECURITY.md).

## Troubleshooting

- **The bot doesn't answer.** Is the relay running (`/status` answers)? Did you send `/on`? Is `TELEGRAM_OWNER_ID` your own id? Look at `state/daemon.log`.
- **`/status` shows no session.** Check the hooks are in your settings (`/hooks` in Claude Code), and that Claude Code runs as `claude.exe`. A session whose process could not be identified is hidden from `/status`: your messages still reach it, through a background copy of the conversation.
- **My message wasn't typed into the terminal.** On purpose when the session is busy or showing a prompt: it waits and reads your message afterwards.
- **Voice notes fail.** Check `whisper-venv` exists next to the scripts (or set `WHISPER_PYTHON`), then look at `state/daemon.log`.

## Limits

- Windows only. Ideas and pull requests for macOS and Linux are welcome.
- The bot can download files up to 20 MB and send up to 50 MB (Telegram limits).
- Telegram shows the start of each reply only (first paragraph, 280 characters). Open the terminal for the rest.

## License

MIT
