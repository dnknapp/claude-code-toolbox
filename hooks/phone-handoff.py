#!/usr/bin/env python3
"""UserPromptSubmit hook: hand a phone session's first message to a full-tool background session.

A session started from the Claude phone app runs headless under `claude remote-control`
and lacks the claude-artifacts and Claude in Chrome tools. A `claude --bg` session in the
same folder has them, and reaches the app through `remoteControlAtStartup`. So the first
message of a phone session starts one, with that message as its task, and this session is
told to reply in one line with the name to open. Later messages stay here, and so does a
first message that is a slash command, which only runs where it is typed.

Detection: a session Remote Control starts runs with CLAUDE_CODE_ENVIRONMENT_KIND=bridge, and
its hooks see that (Claude Code 2.1.346, not a documented interface). The session also has
CLAUDE_CODE_BRIDGE_CHILD_START_DIR, but Claude Code keeps it out of the environment hooks get,
so it is accepted and never required. A background session under a daemon that inherited a
phone session's environment carries ENVIRONMENT_KIND=bridge too, so three checks stop it: the
transcript a phone session's hooks get sits under `<id>/remote-control/`, where a background
session's never does (the box's transcripts, 2026-12-14); CLAUDE_CODE_SESSION_KIND=bg, which
hooks were found not to get (2026-12-14), so it guards only a later Claude Code that passes it;
and the note this hook writes, which every session it starts gets in its first message. Everywhere else, the Mac included, this hook exits at once.

The background session is started through ~/.claude/bin/claude where it exists: a wrapper
that strips the phone session's environment and puts the daemon in its own systemd scope,
because the daemon behind every --bg session keeps the environment of whatever started it.
Without the wrapper, `claude` on PATH is used.

PHONE_HANDOFF_CLAUDE names the command to run instead; the tests point it at a stub.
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
        "can't use the artifact or Chrome tools, so it handed the message to you in the same folder.)")
MARKER_DAYS = 14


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
        with open(path) as f:
            return any('"type":"assistant"' in line.replace(" ", "") for line in f)
    except OSError:
        return False


def claim(sid):
    """Mark the session as handed off; False when it already was. Old markers are pruned."""
    STATE.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - MARKER_DAYS * 86400
    for old in STATE.iterdir():
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    try:
        with open(STATE / sid, "x"):
            return True
    except FileExistsError:
        return False


def phone_env():
    return (os.environ.get("CLAUDE_CODE_ENVIRONMENT_KIND") == "bridge"
            or bool(os.environ.get("CLAUDE_CODE_BRIDGE_CHILD_START_DIR")))


def phone_transcript(path):
    return f"{os.sep}remote-control{os.sep}" in path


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
    if not sid or not prompt.strip() or prompt.lstrip().startswith("/"):
        return
    if not phone_transcript(transcript):
        return
    # A session this hook started: its first message holds the note, wherever Claude Code puts it.
    if NOTE[:40] in prompt:
        return
    if replied_before(transcript) or not claim(sid):
        return

    name = name_for(prompt)
    cwd = data.get("cwd") or os.getcwd()
    # The note goes first, so a message starting with "-" is never read as an option.
    task = f"{NOTE}\n\n{prompt}"
    try:
        p = subprocess.run([CLAUDE, "--bg", "-n", name, task], cwd=cwd,
                           capture_output=True, text=True, timeout=100)
        out = (p.stdout + p.stderr).strip()
        m = re.search(r"backgrounded · ([0-9a-f]{8})", out)
        state = "started" if p.returncode == 0 and m else "unknown" if p.returncode == 0 else "failed"
    except subprocess.TimeoutExpired:
        out, m, state = "no answer after 100 s", None, "unknown"
    except OSError as e:
        out, m, state = str(e), None, "failed"

    if state == "started":
        say(f'This message was handed to a new background session, "{name}" (id {m.group(1)}), '
            "started in this folder with every tool this session lacks. It is doing the work now, "
            "so don't do it here, and don't repeat it. Reply with one line: the message went to "
            f'"{name}"; open it from the session list in the app. If Dan writes again here, '
            "answer here as usual.")
    elif state == "unknown":
        say(f'This message may have been handed to a background session named "{name}": '
            f"`claude --bg` did not confirm it. Run `{CLAUDE} agents --json` in this folder. If a "
            "session with that name is listed, reply with one line telling Dan to open it in the "
            "app, and don't do the work here. If none is, work on the message here and start your "
            f"reply with one line saying the handoff failed. Output of `claude --bg`:\n{out[-600:]}")
    else:
        tail = "\n".join(out.splitlines()[-5:])[:600]
        say("The automatic handoff of this message to a background session failed, so work on it "
            "here. Start your reply with one line saying the handoff failed and why. "
            f"Output of `claude --bg`:\n{tail}")


if __name__ == "__main__":
    main()
