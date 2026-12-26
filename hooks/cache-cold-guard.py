#!/usr/bin/env python3
# Prompt-cache and plan-usage guard for large sessions. The cache lives 1h on a
# subscription; the first message after that re-caches the whole context at 2x
# input price.
#
# Modes:
#   (no args)        UserPromptSubmit hook. Blocks the first message of a cold, large session
#                    once; sending it again passes. A message that reached a `claude --bg`
#                    session on the box from the Claude app goes through instead, since the
#                    app shows a block there as nothing, and the reply says what it cost.
#   --stop           Stop hook, run with `asyncRewake`: the idle saver. It waits beside the
#                    idle session and wakes it (exit 2, message on stderr) to save after
#                    SAVE_AFTER_MINUTES, or, while subagents or `claude --bg` sessions
#                    launched here still work, to keep the cache warm. Every turn starts a new
#                    wait and the older one ends. It replaced a session cron job in 2026-12:
#                    Claude Code lists a session that holds one as Working, so every
#                    finished session past 100k tokens looked busy.
#   --session-start  SessionStart hook. A resumed session has a new process, so a wait left
#                    from the old one ends.
#   --check PATH     What the old cron job runs, in sessions opened before the change: tells
#                    the model to delete the job.
#   --disarm         Run by the save skills at wrap-up: ends the wait, and no later one starts
#                    until the user's next prompt. Leaves it on while background sessions
#                    launched here are still working.
#   --usage          Plan usage and this session's cache state, for agents
#                    (which can't see either). Reads the snapshots that
#                    ~/.claude/statusline.sh writes after every response.

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

IDLE_MINUTES = 55          # cold-guard fallback threshold, a few minutes under the 1h TTL
SAVE_AFTER_MINUTES = float(os.environ.get("CACHE_GUARD_SAVE_AFTER") or 35)
KEEP_WARM_AFTER = float(os.environ.get("CACHE_GUARD_KEEP_AFTER") or 50)  # wake a session with work in flight
                           # this long after its last response, under the 1h TTL
POLL_SECONDS = float(os.environ.get("CACHE_GUARD_POLL") or 30)
BUSY_RETRY_SECONDS = 300   # a due session that is mid-turn or on an open question is asked again after this
STUCK_MINUTES = 120        # subagents silent this long are treated as stuck
KEEP_WARM_MINUTES = 180    # keep a session warm for its background sessions this long without the user. Three or
                           # four wake-ups (0.1x reads) cost well under one cold restart (2x write); past
                           # this the user is likely gone for the day, and saving ends the cost
ORCHESTRATOR_AGENTS = 5    # this many subagent launches marks a session as orchestrating
# The `claude` on PATH may be a wrapper (cmux) whose subcommands fail. ~/.claude/bin/claude is the
# devbox phone-session wrapper, which keeps a phone session's environment out of a daemon
# `claude agents` would start; the box only, since it execs ~/.local/bin/claude.
_CANDIDATES = (("~/.claude/bin/claude",) if sys.platform.startswith("linux") else ()) + ("~/.local/bin/claude",)
CLAUDE_BIN = next((p for p in map(os.path.expanduser, _CANDIDATES) if os.path.exists(p)),
                  os.path.expanduser("~/.local/bin/claude"))
QUEUE_WAIT = 2             # seconds a cold message in a background session is checked for its queue entry
MIN_CONTEXT_TOKENS = int(os.environ.get("CACHE_GUARD_MIN_TOKENS") or 100_000)
TAIL_BYTES = 4_000_000
GUARD_DIR = os.path.expanduser("~/.claude/cache-guard")
CHECK_TAG = "idle-save-check"
RESUME_TAG = "handoff-resume"
# The reply to a wake-up becomes the session's last message, and Claude Code picks the session's
# group in `claude agents` from that message alone. So it repeats the status footer (global
# CLAUDE.md): a bare "ok" or `Open: none` moved a waiting session to Completed.
FOOTER = ("the `Needs input:` and `Also open:` lines from the footer of your last reply, word for word and as plain "
          "text (with no footer, a `Needs input:` line with what the user still has to answer or do), or "
          "`Open: none` when nothing waits on the user")


def now():
    return datetime.now(timezone.utc)


def parse_ts(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def minutes_since(ts):
    return (now() - parse_ts(ts)).total_seconds() / 60


def fmt_minutes(minutes):
    h, m = divmod(int(minutes), 60)
    return f"{h}h {m}m" if h else f"{m}m"


def fmt_epoch(epoch):
    t = datetime.fromtimestamp(epoch)
    day = "" if t.date() == datetime.now().date() else t.strftime("%a ")
    return day + t.strftime("%H:%M")


def read_lines(path, tail=None):
    with open(path, "rb") as f:
        if tail:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - tail))
        return f.read().decode("utf-8", "replace").splitlines()


def entries(lines):
    for raw in lines:
        try:
            d = json.loads(raw)
        except Exception:
            continue
        if not d.get("isSidechain") and d.get("timestamp"):
            yield raw, d


def is_wakeup(text):
    """A wake-up from stop(), or the prompt of a cron job from before it. A message that only mentions the tag is neither."""
    text = text.lstrip()
    return text.startswith(CHECK_TAG) or (
        text.startswith("<task-notification>") and f'blocking error from command "Stop": {CHECK_TAG}:' in text[:500])


def is_tagged(text):
    return is_wakeup(text) or text.lstrip().startswith(RESUME_TAG)


HANDBACK_MARKERS = ("<task-notification>", "<agent-message from=",
                    "<cross-session-message", "[Cross-session idle notice]")


def is_handback(text):
    """Subagent reports, background-task notifications and messages from other sessions also arrive as prompts; nobody resends them."""
    head = text[:300]
    return any(m in head for m in HANDBACK_MARKERS)


def prompt_text(d):
    """The text of a user prompt entry, or None for tool results and non-user entries."""
    if d.get("type") != "user":
        return None
    content = (d.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(c.get("type") == "tool_result" for c in content if isinstance(c, dict)):
            return None
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    return None


def queued_text(d):
    """The text of a prompt that arrived while a turn ran: an attachment, not a user entry."""
    att = d.get("attachment") or {}
    if d.get("type") != "attachment" or att.get("type") != "queued_command":
        return None
    p = att.get("prompt")
    if isinstance(p, list):  # a pasted image makes it a list of content blocks
        p = " ".join(c.get("text", "") for c in p if isinstance(c, dict))
    return p if isinstance(p, str) else None


def last_main_response(lines):
    ts, ctx = None, 0
    for _, d in entries(lines):
        if d.get("subtype") == "compact_boundary":
            # Compacted since: the next message sends the summary, not the conversation measured above.
            ctx = (d.get("compactMetadata") or {}).get("postTokens") or 0
            continue
        usage = (d.get("message") or {}).get("usage") if d.get("type") == "assistant" else None
        sent = sum((usage or {}).get(k) or 0 for k in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        if sent:  # an API error is written as a response with no tokens at all
            ts, ctx = d["timestamp"], sent
    return ts, ctx


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def state_path(session_id):
    return os.path.join(GUARD_DIR, os.path.basename(session_id or "unknown") + ".json")


def load_state(session_id):
    return load_json(state_path(session_id))


def save_state(session_id, state):
    os.makedirs(GUARD_DIR, exist_ok=True)
    with open(state_path(session_id), "w") as f:
        json.dump(state, f)


def snapshot(session_id):
    """This session's statusline snapshot: prompt_cache and rate_limits."""
    return load_json(os.path.join(GUARD_DIR, "status", os.path.basename(session_id or "") + ".json"))


def cold_estimate(session_id, lines):
    """(is_cold, idle_minutes, recache_tokens), preferring Claude Code's own cache numbers."""
    ts, ctx = last_main_response(lines)
    if not ts:
        return False, 0, 0
    idle = minutes_since(ts)
    cache = snapshot(session_id).get("prompt_cache") or {}
    expires = cache.get("expires_at")
    recache = cache.get("recache_tokens_if_cold") or ctx
    if expires:
        return now().timestamp() >= expires - 120, idle, recache
    return idle >= IDLE_MINUTES, idle, recache


def phone_session(path):
    """A session started from the Claude phone app (Remote Control). Its hooks get
    CLAUDE_CODE_ENVIRONMENT_KIND=bridge and a transcript under `<id>/remote-control/`; a
    background session under a daemon that inherited a phone session's environment has the
    variable but a flat transcript (see phone-handoff.py)."""
    return (os.environ.get("CLAUDE_CODE_ENVIRONMENT_KIND") == "bridge"
            and f"{os.sep}remote-control{os.sep}" in (path or ""))


def background_session():
    """True in a `claude --bg` session on the box: one of the hook's ancestors is the daemon's
    `claude bg-pty-host` process (Claude Code 2.1.346; hooks don't get CLAUDE_CODE_SESSION_KIND).
    There every session reaches the Claude app (remoteControlAtStartup), and the app shows a
    background session's blocked message as nothing at all (found 2026-12-14). On the Mac no
    session reaches the app, so a background session keeps the block. CACHE_GUARD_SESSION=bg or
    terminal overrides, for the tests."""
    forced = os.environ.get("CACHE_GUARD_SESSION")
    if forced:
        return forced == "bg"
    if not sys.platform.startswith("linux"):
        return False
    pid = os.getppid()
    for _ in range(12):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return False
        if not out:
            return False
        ppid, _, args = out.partition(" ")
        # The process is `claude bg-pty-host --bg-pty-host <socket> ...`: match the subcommand
        # word, not the string anywhere, which a command that only mentions it would also hold.
        words = args.split()
        if len(words) > 1 and os.path.basename(words[0]) == "claude" and words[1] == "bg-pty-host":
            return True
        if not ppid.strip().isdigit() or int(ppid) <= 1:
            return False
        pid = int(ppid)
    return False


def from_queue(path):
    """True when the message being submitted came through the session's queue, as one sent from the
    Claude app or as a reply in `claude agents` does; one typed in an attached terminal does not.
    Claude Code writes a `dequeue` entry for such a message (2.1.355: 174 of 174 queued and 0 of
    254 typed messages in the box's transcripts), which reached the file 0.07 s after this hook
    started, so look for QUEUE_WAIT seconds."""
    deadline = time.time() + QUEUE_WAIT
    while True:
        for raw in reversed(read_lines(path, 200_000)[-12:]):
            if '"queue-operation"' in raw and '"dequeue"' in raw:
                try:
                    if minutes_since(json.loads(raw)["timestamp"]) < 0.5:
                        return True
                except (ValueError, KeyError):
                    pass
        if time.time() >= deadline:
            return False
        time.sleep(0.05)


def hook():
    data = json.load(sys.stdin)
    prompt = data.get("prompt", "").lstrip()
    if prompt.startswith("/") or is_tagged(prompt):
        return
    path = data.get("transcript_path")
    sid = data.get("session_id")
    if not path or not os.path.exists(path):
        return

    lines = read_lines(path, TAIL_BYTES)
    ts, ctx = last_main_response(lines)
    if not ts or ctx < MIN_CONTEXT_TOKENS:
        return
    state = load_state(sid)
    cold, idle, recache = cold_estimate(sid, lines)

    # Cold guard: block once per idle period; the marker records which response we warned about.
    # Never block a hand-back: the report would be lost, not resent.
    if cold and state.get("warned_ts") != ts and not is_handback(prompt):
        state["warned_ts"] = ts
        save_state(sid, state)
        k = recache // 1000
        if background_session() and not phone_session(path) and from_queue(path):
            # The Claude app shows a blocked message in a background session as nothing at all, so
            # one that may come from there goes through, and the reply says what it cost.
            print(f"[cache-guard] The prompt cache was cold: idle {fmt_minutes(idle)}, so this turn "
                  f"re-caches about {k}k tokens at twice the input price. Start your reply with one "
                  "line telling the user that, then answer as usual.")
        else:
            saved = state.get("saved_at")
            handoff = (f"  - A handoff was saved at {saved}: /clear and start from NEXT.md.\n" if saved
                       else "  - Done with this context? /clear and start from NEXT.md.\n")
            reason = (
                f"Cache is cold: idle {fmt_minutes(idle)}, context ~{k}k tokens. "
                f"Sending now re-caches all ~{k}k at 2x input price "
                "(one turn costing as much as dozens of warm ones).\n"
                "  - Small task (commit, save a file)? Open a fresh session, or run it yourself with `! git ...`.\n"
                + handoff +
                "  - Need this context? Resend your message; it goes through this time."
            )
            print(json.dumps({"decision": "block", "reason": reason}))
            return

    # The session may act on a report that arrives after a save, so the saved handoff no longer
    # covers it: drop the note that names it, and the cold block falls back to its general line.
    if state.get("disarmed") and is_handback(prompt) and state.pop("saved_at", None):
        save_state(sid, state)


def last_human_prompt(lines):
    """Timestamp of the user's last own prompt: not a wake-up, a hand-back, a skill body or a local command."""
    human = None
    for _, d in entries(lines):
        queued = queued_text(d)
        if queued is not None:
            if (d["attachment"].get("origin") or {}).get("kind") == "human" \
                    and not is_tagged(queued) and not is_handback(queued):
                human = d["timestamp"]
            continue
        text = prompt_text(d)
        if text is None:
            continue
        text = text.lstrip()
        if d.get("isMeta"):
            continue
        if not text or text.startswith("<local-command") or text.startswith("<command-"):
            continue
        if (d.get("origin") or {}).get("kind", "human") == "human" \
                and not is_tagged(text) and not is_handback(text):
            human = d["timestamp"]
    return human


def saved_and_quiet(state, lines):
    """True from a save or --disarm until the user's next prompt. The turn that saved ends in this
    time, and so do turns that only handled a late report; neither starts a new wait."""
    if not state.get("disarmed"):
        return False
    human, since = last_human_prompt(lines), state.get("disarmed_at")
    return not human or not since or parse_ts(human) <= parse_ts(since)


def stop():
    """The idle saver. Runs beside the session (asyncRewake), so it can wait as long as it needs."""
    data = json.load(sys.stdin)
    path, sid = data.get("transcript_path"), data.get("session_id")
    if not path or not sid or not os.path.exists(path) or phone_session(path):
        return
    lines = read_lines(path, TAIL_BYTES)
    ts, ctx = last_main_response(lines)
    if not ts or ctx < MIN_CONTEXT_TOKENS:
        return
    # Headless `claude -p` runs end when the turn does.
    if '"entrypoint":"sdk-cli"' in "".join(lines[-50:]):
        return
    state = load_state(sid)
    if saved_and_quiet(state, lines):
        return
    me = f"{os.getpid()}-{time.time():.0f}"
    for key in ("saved_at", "disarmed", "disarmed_at", "armed"):
        state.pop(key, None)
    state["wait"] = me
    save_state(sid, state)
    message = wait(sid, path, me)
    if message:
        print(f"{CHECK_TAG}: {message}", file=sys.stderr)
        sys.exit(2)


def wait(sid, path, me):
    """Sleep until this session is due to save or to be kept warm; return the message that wakes it, or
    None when the wait is over: a later turn's wait took its place, a save or --disarm ended it,
    the conversation is gone, or the cache has expired and waking would pay for it whole."""
    due = 0
    while True:
        time.sleep(POLL_SECONDS)
        if load_state(sid).get("wait") != me:
            return None
        if not os.path.exists(path):
            path = moved_transcript(path)
            if not path:
                return None
        # Wall clock, so a laptop that slept through the wait finds out as soon as it wakes.
        # Activity since only moves the due time later, so the transcript is read when it comes.
        if time.time() < due:
            continue
        size = os.path.getsize(path)
        lines = read_lines(path)
        ts, ctx = last_main_response(lines)
        # Under the limit again: compacted since this wait began, so there is little left to save.
        if not ts or ctx < MIN_CONTEXT_TOKENS:
            return None
        if minutes_since(ts) >= 60 and cold_estimate(sid, lines)[0]:
            return None
        action, minutes = decide(sid, lines, ts)
        if minutes > 0:
            due = time.time() + minutes * 60
            continue
        live = session_status(sid)
        if live == "gone":
            return None
        # A session whose subagents or background commands still run is `busy` between turns too.
        # Unknown counts as busy.
        if live == "waiting" or (live in ("busy", None) and mid_turn(lines)):
            due = time.time() + BUSY_RETRY_SECONDS
            continue
        if load_state(sid).get("wait") != me:
            return None
        # Listing the sessions takes a second or more, long enough for a prompt to arrive.
        if not os.path.exists(path) or os.path.getsize(path) != size:
            continue
        return action(sid)


def mid_turn(lines):
    """True when the transcript stops inside a turn: at a prompt or tool result with no answer yet, or at a tool call."""
    inside = False
    for _, d in entries(lines):
        content = (d.get("message") or {}).get("content")
        if d.get("type") == "assistant":
            inside = isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_use" for c in content)
        elif d.get("type") == "user" and not d.get("isMeta"):
            text = (prompt_text(d) or "").lstrip()
            if not text.startswith(("<local-command", "<command-")):
                inside = not text.startswith("[Request interrupted")
    return inside


def session_status(sid):
    """`status` of this conversation in `claude agents`: busy, waiting (an open question or permission
    prompt) or idle; "gone" when no live process holds it, as after a /clear; None when unknown."""
    listing = agents_listing()
    if listing is None:
        return None
    for a in listing:
        if a.get("sessionId") == sid:
            return a.get("status") if a.get("pid") else "gone"
    return "gone"


def scan(lines):
    """Walk the transcript: last real activity, last user prompt, subagents and
    background shells in flight, orchestration signals, and the background sessions launched here."""
    in_check, last_real, last_user = False, None, None
    agents = {}          # agentId -> ("running" | "done", timestamp of last event)
    shells = set()       # background Bash task ids with no completion notification yet
    sessions = set()     # names, ids and socket addresses of `claude --bg` sessions launched or messaged here
    launches, orchestrating = 0, False
    for raw, d in entries(lines):
        ts = d["timestamp"]
        text = prompt_text(d)
        if text is None:
            text = queued_text(d)
        if text is not None:
            in_check = is_wakeup(text)
            if not in_check and not is_handback(text):
                last_user = ts
        if not in_check:
            last_real = ts

        content = (d.get("message") or {}).get("content")
        if d.get("type") == "assistant" and isinstance(content, list):
            for c in content:
                if not isinstance(c, dict) or c.get("type") != "tool_use":
                    continue
                name, inp = c.get("name"), c.get("input") or {}
                if name == "Workflow" or (name == "Skill" and inp.get("skill") in ("parallel-tracks", "handoff")):
                    orchestrating = True
                if name == "SendMessage" and inp.get("to") in agents:
                    agents[inp["to"]] = ("running", ts)
                elif name == "SendMessage" and inp.get("to"):
                    sessions.add(inp["to"])
                cmd = (inp.get("command") or "") if name == "Bash" else ""
                if "--bg" in cmd:
                    sessions.update(m[1] for m in re.findall(r"""(?:-n|--name)\s+(["'])(.+?)\1""", cmd))
        sessions.update(re.findall(r"backgrounded · ([0-9a-f]{8})", raw))
        # Launches and completions can land in tool results, queued messages, or attachments,
        # so match the raw line rather than one entry type.
        for a in re.findall(r"Async agent launched successfully.{0,400}?agentId: (\w+)", raw):
            agents[a] = ("running", ts)
            launches += 1
        for a in re.findall(r"Command running in background with ID: (\w+)|moved to the background \(ID: (\w+)\)", raw):
            shells.add(a[0] or a[1])
        for a in re.findall(r"<task-id>(\w+)</task-id>", raw) + re.findall(r'agent-message from=\\?"(\w+)', raw):
            shells.discard(a)
            if a in agents:
                agents[a] = ("done", ts)

    running = {a: t for a, (s, t) in agents.items() if s == "running"}
    return (last_real, last_user, running, shells,
            orchestrating or launches >= ORCHESTRATOR_AGENTS, sessions)


def agents_listing():
    """`claude agents --json`, or None when it can't be read."""
    exe = CLAUDE_BIN if os.path.exists(CLAUDE_BIN) else shutil.which("claude")
    try:
        return json.loads(subprocess.run([exe, "agents", "--json"], stdin=subprocess.DEVNULL,
                                         capture_output=True, text=True, timeout=20).stdout)
    except Exception:
        return None


def background_sessions(keys, own_sid):
    """Live `claude --bg` sessions matching `keys` (from scan), as {'id "name"': state}; state 'working' means mid-task."""
    if not keys:
        return {}
    found = {}
    for a in agents_listing() or []:
        pid = a.get("pid")
        # Entries without a pid are stale: the session is gone even if its state still says working.
        if a.get("kind") != "background" or not pid or a.get("sessionId") == own_sid:
            continue
        if not ({a.get("id"), a.get("name"), a.get("sessionId")} & keys
                or any(k.endswith(f"/{pid}.sock") for k in keys)):
            continue
        working = a.get("status") == "busy" or a.get("state") == "working"
        found[f'{a.get("id")} "{a.get("name")}"'] = "working" if working else (a.get("state") or a.get("status") or "idle")
    return found


def working_sessions(found):
    return sorted(k for k, s in found.items() if s == "working")


def moved_transcript(path):
    """EnterWorktree and ExitWorktree move a live transcript into the project directory of the new
    cwd, so the path the Stop hook was given goes missing while its session carries on."""
    hits = glob.glob(os.path.join(os.path.dirname(os.path.dirname(path)), "*", os.path.basename(path)))
    return max(hits, key=os.path.getmtime) if hits else None


def decide(sid, lines, last_response):
    """(what to do, minutes until it is due) for an idle session."""
    last_real, last_user, running, shells, orchestrating, launched = scan(lines)
    idle = minutes_since(last_real) if last_real else 0
    if idle < SAVE_AFTER_MINUTES:
        return None, SAVE_AFTER_MINUTES - idle
    stuck = bool(running) and idle >= STUCK_MINUTES
    sessions = background_sessions(launched, sid)
    working = working_sessions(sessions)
    away = minutes_since(last_user) if last_user else idle
    if (running and not stuck) or (working and away < KEEP_WARM_MINUTES):
        # Stay warm, so the reports, idle notices and the user's own check-ins don't each pay for
        # a cold restart. Looked at again every few minutes: the work may end without a turn here.
        left = KEEP_WARM_AFTER - minutes_since(last_response)
        waits = [f"{len(running)} subagent(s)"] if running else []
        waits += [f"background session {k}" for k in working]
        return (lambda _: keep_warm(waits)), min(left, 5) if left > 0 else 0
    return (lambda s: save(s, idle, running if stuck else {}, shells, orchestrating, sessions)), 0


def keep_warm(waits):
    return (f"this turn only keeps the prompt cache warm while work started here runs ({'; '.join(waits)}). Use no "
            f"tools. Reply with one line, `Still waiting on` and what that work is, then {FOOTER}.")


def save(sid, idle, stuck, shells, orchestrating, sessions):
    state = load_state(sid)
    state["saved_at"] = datetime.now().strftime("%H:%M")
    state["disarmed"] = True
    state["disarmed_at"] = now().isoformat()
    state.pop("wait", None)
    save_state(sid, state)
    tail = ("Then stop on a short report that ends with the status footer as usual: the same `Needs input:` and "
            "`Also open:` lines as before this save, or `Open: none`, so the session still shows what it waits for.")
    notes = ""
    if stuck:
        notes = (f" {len(stuck)} subagent(s) launched here have been silent for over "
                 f"{fmt_minutes(STUCK_MINUTES)} ({', '.join(sorted(stuck))}); record them as in flight.")
    if shells:
        # A command that times out is moved to the background and can run until the session exits.
        notes += (f" {len(shells)} background shell command(s) never reported ({', '.join(sorted(shells))}): "
                  "read each one's output file, stop any that is hung or no longer needed with TaskStop, "
                  "and record any left running on purpose (a dev server) in the handoff.")
    if sessions:
        listed = "; ".join(f"{k}: {s}" for k, s in sorted(sessions.items()))
        notes += (f" Background sessions launched here: {listed}. Record each one's state in the handoff; "
                  "leave them running, since their idle notices still reach this session.")
    # A slot's reviews count as subagent launches, but its save is one NEXT.md bullet, not a run file.
    if orchestrating and not state.get("slot"):
        return (f"SAVE (orchestrator run): idle {fmt_minutes(idle)}; the prompt cache goes cold within the hour."
                f"{notes} The user is away, so wait on no answer: invoke the handoff skill to bring this "
                f"run's handoff file up to date. {tail}")
    return (f"SAVE: idle {fmt_minutes(idle)}; the prompt cache goes cold within the hour.{notes} "
            "The user is away, so wait on no answer: invoke the save-session skill now and "
            f"record any open questions in NEXT.md as well. {tail}")


def check(path):
    """A cron job made before the idle saver became a Stop hook is still firing."""
    sid = os.path.splitext(os.path.basename(path))[0]
    print(f"This job is no longer used. CronList and CronDelete every job whose prompt contains {sid}. "
          f"Then reply with only {FOOTER}.")


def usage():
    # Local clock first: run files take their timestamps from this line.
    print(f"Now {datetime.now():%H:%M}.")
    snap = load_json(os.path.join(GUARD_DIR, "usage.json"))
    limits = snap.get("rate_limits") or {}
    if not limits:
        print("Plan usage: unknown (no statusline snapshot yet; it appears after the first response "
              "in any session on a Pro/Max plan).")
        return
    age = (now().timestamp() - snap.get("captured_at", 0)) / 60
    parts = []
    for key, label in (("five_hour", "5-hour"), ("seven_day", "weekly")):
        w = limits.get(key)
        if not w:
            continue
        resets = w.get("resets_at") or 0
        if resets and resets <= now().timestamp():
            parts.append(f"{label} window has reset since the snapshot (treat as ~0%)")
        else:
            left = fmt_minutes((resets - now().timestamp()) / 60)
            parts.append(f"{label} {w.get('used_percentage', 0):.0f}% used, resets {fmt_epoch(resets)} (in {left})")
    print(f"Plan usage (snapshot {fmt_minutes(age)} old): " + " · ".join(parts))

    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    cache = snapshot(sid).get("prompt_cache") or {}
    if cache:
        recache = (cache.get("recache_tokens_if_cold") or 0) // 1000
        warm = (f"warm until {fmt_epoch(cache['expires_at'])}" if cache.get("warm") and cache.get("expires_at")
                else "cold")
        print(f"This session's cache: {warm}; a cold restart re-caches ~{recache}k tokens.")


def disarm():
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    # The user stepping away isn't quitting: while background sessions launched here still work,
    # the idle saver is what keeps this session warm for them. A phone session's nested
    # `<id>/remote-control/` transcript is left out on purpose: no idle saver runs there.
    paths = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}.jsonl")) if sid else []
    lines = read_lines(paths[0]) if paths else []
    # After an unattended save the saver is off already, whatever still works.
    if lines and not saved_and_quiet(load_state(sid), lines):
        launched = scan(lines)[-1]
        working = working_sessions(background_sessions(launched, sid))
        if working:
            print(f"Nothing to do. Background sessions launched here are still working ({', '.join(working)}), so "
                  "the idle saver stays on and keeps this session's cache warm until they finish, for up to "
                  f"{fmt_minutes(KEEP_WARM_MINUTES)} without the user.")
            return
    if sid:
        state = load_state(sid)
        state.pop("wait", None)
        state["disarmed"] = True  # a late report must not start another wait
        state["disarmed_at"] = now().isoformat()
        state["saved_at"] = datetime.now().strftime("%H:%M")  # the cold block then says a handoff exists
        save_state(sid, state)
    print("Idle saver off until the user's next message. Nothing else to do.")


def session_start():
    data = json.load(sys.stdin)
    if data.get("source") != "resume":
        return
    sid = data.get("session_id")
    state = load_state(sid)
    if state.pop("wait", None):
        save_state(sid, state)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if mode == "--check" and len(sys.argv) > 2:
            check(sys.argv[2])
        elif mode == "--usage":
            usage()
        elif mode == "--disarm":
            disarm()
        elif mode == "--session-start":
            session_start()
        elif mode == "--stop":
            stop()
        else:
            hook()
    except Exception as e:
        if mode == "--usage":
            print(f"Plan usage: unavailable ({e}).")
        # never get between the user and their session because of a guard bug
