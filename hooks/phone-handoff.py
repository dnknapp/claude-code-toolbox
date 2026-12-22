#!/usr/bin/env python3
"""UserPromptSubmit hook: hand a phone session's first message to a background session.

Why: so work started on the phone can be picked up in the terminal, and back. A session
started from the Claude phone app runs headless under `claude remote-control`, where no
terminal can attach to it. A `claude --bg` session opens in both places: in a terminal through
`claude agents` or `claude attach`, and in the app through `remoteControlAtStartup`. It also
has the Claude in Chrome tools, which a phone session lacks. Phone sessions getting the
artifact tools (2.1.355) is no reason to remove this hook; that was tried and put back
(2026-12-22).

So the first message of a phone session starts a background session in the same folder, with
that message as its task, and this session is told to reply in one line with the name to open.
Later messages stay here.

A first message that is a slash command goes over exactly as typed, since it runs as a command
only at the start of a message; the note and any photos go in the new session's system prompt.
It is blocked here, with the new session's name as the reason, so the command can't run in both.
Built-in commands such as /model never reach this hook, and don't count as the first message
(2.1.355).

Photos go along as paths: the hook's input lists the message's attachments,
each photo with the path of a copy Claude Code saved on this machine (`attachments`, seen on
2.1.355, not a documented interface). A PDF is listed without a path, so it can't go along, and
the reply tells Dan to send it again in the new session.

Detection: a session Remote Control starts runs with CLAUDE_CODE_ENVIRONMENT_KIND=bridge, and
its hooks see that (Claude Code 2.1.346 and 2.1.355, not a documented interface). The session also has
CLAUDE_CODE_BRIDGE_CHILD_START_DIR, but Claude Code keeps it out of the environment hooks get,
so it is accepted and never required. A background session under a daemon that inherited a
phone session's environment carries ENVIRONMENT_KIND=bridge too, so four checks stop it: the
transcript a phone session's hooks get sits under `<id>/remote-control/`, where a background
session's never does (the box's transcripts, 2026-12-14); CLAUDE_CODE_SESSION_KIND=bg, which
hooks were found not to get (2026-12-14), so it guards only a later Claude Code that passes it;
the note this hook writes, which a session it starts gets in its first message, unless that is a
slash command; and the `claude bg-pty-host` process every background session runs under.
Everywhere else, the Mac included, this hook exits at once.

The background session is started through ~/.claude/bin/claude where it exists: a wrapper
that strips the phone session's environment and puts the daemon in its own systemd scope,
because the daemon behind every --bg session keeps the environment of whatever started it.
Without the wrapper, `claude` on PATH is used.

PHONE_HANDOFF_CLAUDE names the command to run instead, PHONE_HANDOFF_TIMEOUT the seconds to wait
for it, and PHONE_HANDOFF_SESSION the kind of session (phone or bg); the tests set them.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
STATE = HOME / ".claude" / "phone-handoff"
WRAPPER = HOME / ".claude" / "bin" / "claude"
CLAUDE = os.environ.get("PHONE_HANDOFF_CLAUDE") or (str(WRAPPER) if WRAPPER.exists() else "claude")
NOTE = ("(Dan sent the message below from the Claude phone app. The phone session it reached "
        "handed it to you, a background session in the same folder, so that he can work with "
        "you from the phone and the terminal.)")
MARKER_DAYS = 14
# Seconds. Stays under the hook's timeout in settings.json, so the hook can report a slow start.
START_TIMEOUT = float(os.environ.get("PHONE_HANDOFF_TIMEOUT") or 100)
# `/slots start 12`, `/figma:figma-use`; not a message that opens with a path, `/home/dan/x.png is broken`.
# `/tmp is full` matches too, and is no worse for it: Claude Code reads it as plain text.
SLASH_COMMAND = re.compile(r"\s*/[^\s/]+(\s|$)")


def say(context):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "additionalContext": context}}))


def name_for(prompt):
    words = re.sub(r"\s+", " ", prompt).strip().lstrip("-/ ")
    if len(words) > 48:
        words = words[:48].rsplit(" ", 1)[0] + "…"
    return words or "phone handoff"


def replied_before(path):
    """True when the transcript already holds a reply: a session that was running when this
    hook was deployed, or one resumed, is past its first message."""
    try:
        with open(path, errors="replace") as f:
            return any('"type":"assistant"' in line.replace(" ", "") for line in f)
    except OSError:
        return False


def claim(sid):
    """Mark the session as handed off; False when it already was. Old markers are pruned. With
    nowhere to write one, the message is still handed off, and so is any later one sent before the
    first reply is in the transcript, where replied_before() finds it."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - MARKER_DAYS * 86400
        for old in STATE.iterdir():
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        return True
    try:
        with open(STATE / sid, "x"):
            return True
    except FileExistsError:
        return False
    except OSError:
        return True


def attachments(data):
    """(paths of the message's attachments, whether one may have been left behind). A message with
    none has no `attachments` key, and neither would one from a Claude Code that doesn't pass them."""
    found = data.get("attachments")
    if not isinstance(found, list):
        return [], True
    paths = [a.get("file_path") if isinstance(a, dict) else None for a in found]
    there = [p for p in paths if isinstance(p, str) and os.path.isfile(p)]
    return there, len(there) < len(found)


def phone_env():
    return (os.environ.get("CLAUDE_CODE_ENVIRONMENT_KIND") == "bridge"
            or bool(os.environ.get("CLAUDE_CODE_BRIDGE_CHILD_START_DIR")))


def phone_transcript(path):
    return f"{os.sep}remote-control{os.sep}" in path


def background_session(pid=None):
    """True under a `claude bg-pty-host` process, where every background session runs (2.1.355).
    That process sets its own title, so the two words arrive as one argument: split on spaces too.
    PHONE_HANDOFF_SESSION=phone or bg overrides, for the tests."""
    forced = os.environ.get("PHONE_HANDOFF_SESSION")
    if forced:
        return forced == "bg"
    pid = pid or os.getppid()
    for _ in range(12):
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").split()
            stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        except OSError:
            return False
        if len(args) > 1 and os.path.basename(args[0]) == b"claude" and args[1] == b"bg-pty-host":
            return True
        pid = int(stat.rpartition(")")[2].split()[1])
        if pid <= 1:
            return False
    return False


def main():
    # The box only: on the Mac nobody asked for it, and there is no systemd scope to start it in.
    if not sys.platform.startswith("linux") or not phone_env():
        return
    if os.environ.get("CLAUDE_CODE_SESSION_KIND") == "bg":
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or ""))
    prompt = data.get("prompt") or ""
    transcript = str(data.get("transcript_path") or "")
    files, left_behind = attachments(data)
    if not sid or not (prompt.strip() or files):
        return
    if not phone_transcript(transcript):
        return
    # A session this hook started: its first message holds the note, wherever Claude Code puts it.
    if NOTE[:40] in prompt:
        return
    if background_session() or replied_before(transcript) or not claim(sid):
        return

    name = name_for(prompt)
    cwd = data.get("cwd") or os.getcwd()
    photos = "\n\nAttached to the message; open each with Read:\n" + "\n".join(files) if files else ""
    command = bool(SLASH_COMMAND.match(prompt))
    if command:
        args = ["--append-system-prompt", NOTE.replace("the message below", "your first message") + photos,
                prompt.strip()]
    else:
        # The note goes first, so a message starting with "-" is never read as an option.
        args = [f"{NOTE}\n\n{prompt.strip() and prompt or '(No text, only what is attached.)'}{photos}"]
    resend = (" If his message came with an image or a file, add that the new session didn't get "
              + ("all of it" if files else "it") + " and he needs to send it there.") if left_behind else ""
    began = int(time.time() * 1000)
    try:
        p = subprocess.run([CLAUDE, "--bg", "-n", name, *args], cwd=cwd,
                           capture_output=True, text=True, errors="replace", timeout=START_TIMEOUT)
        out = (p.stdout + p.stderr).strip()
        m = re.search(r"backgrounded · ([0-9a-f]{8})", out)
        state = "started" if p.returncode == 0 and m else "unknown" if p.returncode == 0 else "failed"
    except subprocess.TimeoutExpired:
        out, m, state = f"no answer after {START_TIMEOUT:g} s", None, "unknown"
    except (OSError, ValueError) as e:  # ValueError: a NUL or lone surrogate can't be an argument
        out, m, state = str(e), None, "failed"

    if state == "started" and command:
        # Blocked, since a command told to stand down could still run here as well.
        print(json.dumps({"decision": "block", "reason":
                          f'Nothing went wrong: this command is running in a new background session, "{name}", '
                          "so don't send it again here. "
                          "Open it from the session list in the app, or in a terminal with "
                          f"`claude attach {m.group(1)}`."
                          + (" An image or file in the message didn't reach it, so send that again there."
                             if left_behind and "attachments" in data else "")}))
    elif state == "started":
        say(f'This message was handed to a new background session, "{name}" (id {m.group(1)}), '
            "started in this folder, which Dan can open from the phone and the terminal. It is doing the work now, "
            "so don't do it here, and don't repeat it. Reply with one line: the message went to "
            f'"{name}"; open it from the session list in the app.{resend} '
            "If Dan writes again here, answer here as usual.")
    elif state == "unknown":
        say(f'This message may have been handed to a background session named "{name}": '
            f"`claude --bg` did not confirm it. Run `{CLAUDE} agents --json` in this folder. If a "
            f"session with that name and a `startedAt` of {began} or later is listed (an older one "
            "with the same name is another message's), reply with one line telling Dan to open it in the "
            f"app, and don't do the work here.{resend} If no such session is listed, work on the message here and start your "
            f"reply with one line saying the handoff failed. Output of `claude --bg`:\n{out[-600:]}")
    else:
        tail = "\n".join(out.splitlines()[-5:])[:600]
        say("The automatic handoff of this message to a background session failed, so work on it "
            "here. Start your reply with one line saying the handoff failed and why. "
            f"Output of `claude --bg`:\n{tail}")


if __name__ == "__main__":
    main()
