#!/bin/bash
# SessionStart hook with two branches for auto-memory:
#
# 1. LOAD: when autoMemoryDirectory resolves to a path in any settings layer,
#    give the assistant the resolved directory and NEXT.md as context, so it
#    doesn't fall back to the slug-derived default path, and show the user how
#    many to-dos NEXT.md holds and the first few, shortened.
#
# 2. NAG: when no autoMemoryDirectory is set anywhere, prompt the user to
#    run /setup-memory to redirect into a visible .memory/ in the repo.
#
# After a clear, resume or compact, LOAD gives the assistant its context and shows
# the user nothing, and NAG stays quiet.
#
# Both branches are no-op when:
# - cwd is not in a git repo
# - cwd is under ~/.claude (don't redirect Claude's own config dir)
# - autoMemoryEnabled is false anywhere visible
#
# Only the NAG branch is suppressed by memorySetupNagSkipped: true in the
# repo's settings.local.json. The LOAD branch always fires when applicable —
# that flag silences the setup nag, not memory loading.
#
# Settings-layer precedence for autoMemoryDirectory (highest first):
#   <repo>/.claude/settings.local.json
#   ~/.claude/settings.json
#   /Library/Application Support/ClaudeCode/managed-settings.json (Linux: /etc/claude-code/)

set -u

input=$(cat)

source_field=$(printf '%s' "$input" | /usr/bin/python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("source",""))
except Exception:
    pass' 2>/dev/null)

# The LOAD branch runs on startup AND on clear/resume/compact: after a /clear the
# context is wiped, and without a re-inject NEXT.md is gone for the rest of that
# session. Only `startup` gets the visible note; repeating it on every
# clear would be noise.
case "$source_field" in
    startup)               VISIBLE=1 ;;
    clear|resume|compact)  VISIBLE=0 ;;
    *)                     exit 0 ;;
esac

# Must be in a git repo
repo_root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0

# Don't fire inside ~/.claude itself
case "$repo_root" in
    "$HOME/.claude"*) exit 0 ;;
esac

# JSON probe: read a top-level key from a JSON file. Path passed via env to
# avoid quoting issues. Prints the key's value (JSON-encoded) or empty.
read_json_key() {
    F="$1" K="$2" /usr/bin/python3 -c '
import json, os, sys
try:
    with open(os.environ["F"]) as fp:
        d = json.load(fp)
    v = d.get(os.environ["K"])
    if v is None:
        sys.exit(0)
    print(json.dumps(v))
except Exception:
    sys.exit(0)
' 2>/dev/null
}

local_settings="$repo_root/.claude/settings.local.json"
user_settings="$HOME/.claude/settings.json"
managed_settings="/Library/Application Support/ClaudeCode/managed-settings.json"
[ "$(uname -s)" = Linux ] && managed_settings="/etc/claude-code/managed-settings.json"

# Auto-memory globally disabled? Don't fire either branch.
for f in "$user_settings" "$local_settings"; do
    [ -f "$f" ] || continue
    if [ "$(read_json_key "$f" autoMemoryEnabled)" = "false" ]; then
        exit 0
    fi
done

# Resolve autoMemoryDirectory: local > user > managed.
resolved_dir_json=""
for f in "$local_settings" "$user_settings" "$managed_settings"; do
    [ -f "$f" ] || continue
    val=$(read_json_key "$f" autoMemoryDirectory)
    if [ -n "$val" ]; then
        resolved_dir_json="$val"
        break
    fi
done

# LOAD branch. Two audiences, deliberately different payloads:
#
#   additionalContext (model only) — resolved path + NEXT.md. Claude Code loads
#     the MEMORY.md index itself (see "model-facing" below).
#
#   systemMessage (user reads this) — how many to-dos are open, then the first
#     few, one short line each: enough to scan. All 40 lines were too much, and a
#     line that only offered the list (2026-12-14 to 12-25) got ignored while the
#     to-dos piled up. A session started from the Claude app gets the count alone:
#     the app puts "SessionStart:startup says:" before every line.
if [ -n "$resolved_dir_json" ]; then
    DIR_JSON="$resolved_dir_json" REPO_ROOT="$repo_root" VISIBLE="$VISIBLE" \
    /usr/bin/python3 -c '
import json, os, re

raw = os.environ["DIR_JSON"]
try:
    path = json.loads(raw)
except Exception:
    path = raw

# A relative autoMemoryDirectory is relative to the repo, not to wherever the
# session was launched from. Resolving against cwd silently reports "0 memories"
# from a subdirectory.
mem_dir = os.path.expanduser(path)
if not os.path.isabs(mem_dir):
    mem_dir = os.path.join(os.environ["REPO_ROOT"], mem_dir)
header = "Auto-memory directory for this repo: `" + mem_dir + "`"


def read(name):
    try:
        with open(os.path.join(mem_dir, name)) as fp:
            return fp.read()
    except Exception:
        return ""


def clamp(text, cap):
    lines = text.rstrip().splitlines()
    if len(lines) > cap:
        return "\n".join(lines[:cap]) + "\n... [truncated]"
    return "\n".join(lines)


def short(item):
    """A to-do as one plain line: the app and the terminal show this text as it is."""
    item = " ".join(item.split())
    # A memory link after the last sentence goes; one a sentence needs keeps its name.
    item = re.sub(r"(?<=[.!?])(\s*\(?(\b[Ss]ee )?\[\[[^\]]*\]\]\)?[.,]?)+$", "", item)
    item = re.sub(r"\[\[([^\]]*)\]\]", r"\1", item)
    item = re.sub(r"\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)", r"\1", item)
    item = re.sub(r"(`[^`]*`)|\*\*", lambda m: m.group(1) or "", item).replace("`", "").strip()
    if len(item) > WIDTH:
        cut = item[:WIDTH + 1].rsplit(" ", 1)[0]
        if len(cut) < WIDTH // 2 or len(cut) > WIDTH:
            cut = item[:WIDTH]
        item = cut.rstrip(" ,;:.(—") + "…"
    return item


SHOWN, WIDTH = 8, 90
PHONE = os.environ.get("CLAUDE_CODE_ENVIRONMENT_KIND") == "bridge"
nxt = read("NEXT.md").strip()


# --- model-facing ---
# The MEMORY.md index is deliberately NOT injected here. Claude Code loads it
# natively into context from this same directory (verified 2026-08-12: a dev-kit
# session reported 57 index entries from the native harness auto-memory block,
# alongside the copy this hook was adding). Emitting it again was pure duplication,
# and since
# the harness truncates any single hook output field at ~10KB, the duplicate was
# the copy that got cut, while the native one arrived whole.
#
# NEXT.md is different: it is not part of the native memory system, so this hook
# is the only thing that puts it in context.
ctx = [header]
if nxt:
    ctx.append("Session continuity (`NEXT.md`) — where the last session left off:\n\n"
               + clamp(nxt, 120))
    if os.environ.get("VISIBLE") == "1":
        ctx.append("The user saw how many to-dos are open" + ("" if PHONE else
                   " and at most the first %d, cut short" % SHOWN) + ". When they "
                   "ask for the list, show them its Next up and Watch out sections.")
context_msg = "\n\n".join(ctx)

# --- user-facing ---
if nxt:
    # An item runs on over the indented lines below it that start no bullet of their own.
    items = re.findall(r"^[ \t]*- \[ \][ \t]+(\S.*(?:\n[ \t]+(?![-*+] |\d+[.)] )\S.*)*)", nxt, re.M)
    when = re.search(r"^_Updated ([0-9]{4}-[0-9]{2}-[0-9]{2})", nxt, re.M)
    visible = "%s to-do%s open in NEXT.md" % (len(items) or "No", "" if len(items) == 1 else "s")
    if when:
        visible += ", updated " + when.group(1)
    if not PHONE:
        visible += "".join("\n  - " + short(i) for i in items[:SHOWN])
        if len(items) > SHOWN:
            visible += "\n  + %d more" % (len(items) - SHOWN)
else:
    visible = "No `NEXT.md` to-do list yet: `/save-session` at the end of a session starts one."

out = {
    "hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": context_msg,
    },
}
if os.environ.get("VISIBLE") == "1":
    out["systemMessage"] = visible
print(json.dumps(out))
'
    exit 0
fi

# NAG branch: no autoMemoryDirectory anywhere. Suppressible per-repo.
# Startup only — nagging again on every clear/resume would be noise.
[ "$VISIBLE" = "1" ] || exit 0

if [ -f "$local_settings" ]; then
    if [ "$(read_json_key "$local_settings" memorySetupNagSkipped)" = "true" ]; then
        exit 0
    fi
fi

REPO="$repo_root" /usr/bin/python3 -c '
import json, os
repo = os.environ["REPO"]
msg = (
    "\n\nAuto-memory for `" + repo + "` is going to the default hidden location under `~/.claude/projects/`.\n\n"
    "- Run `/setup-memory` to redirect it into a visible `.memory/` folder in this repo\n"
    "- Run `/setup-memory skip` to silence this notice"
)
print(json.dumps({"systemMessage": msg}))
'

exit 0
