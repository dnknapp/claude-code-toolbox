#!/usr/bin/env bash
# Commit a memory directory on the branch its own repo has checked out, then push that branch
# when every change it would push is inside the memory directory.
# Usage: commit-memory.sh <memory-dir> "<what changed>"
# Prints one line for the report. Exit 0 = committed, skipped or nothing to do, pushed or not
# (a failed push is reported in the line); exit 1 = git refused the add or the commit
# (its message is printed above the line).
set -u
dir=${1:?memory dir}
what=${2:?commit subject}

[ -d "$dir" ] || { echo "skip: $dir does not exist"; exit 0; }
# Run git from inside the directory, so a slot worktree's session reaches the repo that holds it.
cd "$dir" || exit 1
git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  || { echo "skip: $dir is not in a git work tree"; exit 0; }
top=$(git rev-parse --show-toplevel)

git check-ignore -q .
case $? in
  0) echo "skip: $dir is ignored in $top"; exit 0 ;;
  1) ;;
  *) echo "skip: git check-ignore failed in $top"; exit 0 ;;
esac

# Another session's merge, cherry-pick, revert or rebase owns the index; staging into it would ride
# along with their commit.
for marker in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply; do
  [ -e "$(git rev-parse --git-path "$marker")" ] \
    && { echo "skip: $top has a ${marker%_HEAD} in progress; memory left uncommitted"; exit 0; }
done

# On a detached HEAD the commit would belong to no branch and be lost.
branch=$(git symbolic-ref -q --short HEAD) \
  || { echo "skip: $top has a detached HEAD; memory left uncommitted"; exit 0; }

# A refusal unstages what this script staged, so nobody else's next commit takes it.
refused() { git reset -q -- . 2>/dev/null; echo "$1 refused in $top (message above); memory left uncommitted"; exit 1; }

git add -A -- . || refused "git add"
if git diff --cached --quiet -- .; then
  msg="nothing to commit in $dir"
else
  # The pathspec keeps out whatever other sessions have staged elsewhere.
  git commit -q -m "memory: $what" -- . || refused "commit"
  msg="committed $(git rev-parse --short HEAD) on $branch in $top"
fi

# Push, so a save leaves nothing behind on this machine. Dan asked for this push on every branch,
# main and dev included, as long as it carries only memory changes.
upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null) \
  || { echo "$msg; not pushed: $branch has no upstream"; exit 0; }
remote=$(git config "branch.$branch.remote")
# A feature branch left tracking origin/dev would push onto dev.
[ "$(git config "branch.$branch.merge")" = "refs/heads/$branch" ] \
  || { echo "$msg; not pushed: $branch tracks $upstream, another branch"; exit 0; }
# Pin the commit: another session in this checkout may commit between the check and the push.
sha=$(git rev-parse HEAD)
[ -n "$(git rev-list -n 1 "$upstream..$sha")" ] || { echo "$msg; $upstream already has it"; exit 0; }
# A push sends every unpushed commit on the branch, and in a shared checkout some may be another
# session's work in progress. Judge by the paths every unpushed commit touches, not by commit
# subjects (a "memory:" commit can touch code too) and not by the net diff (a file added and then
# removed still goes out in the history). --diff-merges=first-parent counts what a merge brings in,
# --no-renames shows a moved file's old path, and -z keeps non-ASCII names unquoted.
prefix=$(git rev-parse --show-prefix)
outside=$(git log --no-renames --diff-merges=first-parent --format= --name-only -z "$upstream..$sha" |
  while IFS= read -r -d '' p; do
    p=${p#$'\n'}
    case $p in ("") ;; ("$prefix"*) ;; (*) echo "$p" ;; esac
  done
  # An empty list from a failed git log would read as "all memory": fail closed instead.
  [ "${PIPESTATUS[0]}" -eq 0 ] || echo "<git log failed>")
case $outside in (*"<git log failed>"*)
  echo "$msg; not pushed: could not list the unpushed changes (message above)"; exit 0 ;;
esac
[ -z "$outside" ] \
  || { echo "$msg; not pushed: $branch has unpushed changes outside $dir"; exit 0; }
# An idle save must not hang on an unreachable host: fail fast unless the user set their own ssh command.
[ -n "${GIT_SSH_COMMAND:-}" ] || git config core.sshCommand >/dev/null \
  || export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=2"
# The check above trusts the local copy of the upstream. Ask the remote: a branch deleted there
# after its PR merged would be recreated by the push, and one that moved on has changes unchecked.
live=$(GIT_TERMINAL_PROMPT=0 git ls-remote --exit-code "$remote" "refs/heads/$branch" 2>/dev/null) \
  || { echo "$msg; not pushed: $remote has no $branch now (merged and deleted?), or could not be reached"; exit 0; }
[ "${live%%[[:space:]]*}" = "$(git rev-parse "$upstream")" ] \
  || { echo "$msg; not pushed: $upstream has moved on; pull, then save again"; exit 0; }
if GIT_TERMINAL_PROMPT=0 git push -q "$remote" "$sha:refs/heads/$branch" 2>&1; then
  echo "$msg; pushed to $upstream"
else
  echo "$msg; push to $upstream failed (message above); the commit stays local"
fi
