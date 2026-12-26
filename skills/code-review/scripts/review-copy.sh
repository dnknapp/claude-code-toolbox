#!/bin/bash
# Give a review its own copy of a repo, which nothing the reviewer runs can reach back from.
#
#   review-copy.sh <repo> [<parent folder>]     make a copy, print its path
#   review-copy.sh --refresh <repo> <copy>      bring it up to date, print its path
#
# The copy is a clone with the repo's working files laid over it, uncommitted work included.
# Copying the files alone goes wrong in a git worktree: there `.git` is a file that points at the
# live repo, so a checkout in the copy moves the author's HEAD.
# node_modules is left out, and a refresh keeps the copy's own.
set -euo pipefail

refresh=false
[[ "${1:-}" == "--refresh" ]] && { refresh=true; shift; }
[[ $# -ge 1 ]] || { echo "usage: review-copy.sh [--refresh] <repo> [<folder>]" >&2; exit 2; }
repo="$(git -C "$1" rev-parse --show-toplevel)"

if $refresh; then
    copy="$(cd "${2:?the copy to refresh}" && pwd)"
    # Swapped arguments would write the copy over the author's repo.
    [[ "$(git -C "$copy" config --local --get review.copyOf || true)" == "$repo" ]] \
        || { echo "$copy is not a review copy of $repo" >&2; exit 2; }
else
    parent="${2:-${TMPDIR:-/tmp}}"
    mkdir -p "$parent"
    parent="$(cd "$parent" && pwd)"
    copy="$(mktemp -d "${parent%/}/review.XXXXXX")"
    git clone -q --no-checkout "$repo" "$copy"
    git -C "$copy" config review.copyOf "$repo"
    # A clone's origin is the live repo, and its origin/* are that repo's local branches.
    git -C "$copy" remote remove origin
    if url="$(git -C "$repo" remote get-url origin 2>/dev/null)"; then
        git -C "$copy" remote add origin "$url"
    fi
    # The submodules' own git folders are not in the copy, and git stops when it looks for changes
    # inside one. A commit that moves a submodule still shows.
    git -C "$copy" config diff.ignoreSubmodules dirty
fi

# Files ignored only on this machine would otherwise show up as untracked.
exclude="$(git -C "$repo" rev-parse --path-format=absolute --git-path info/exclude)"
if [[ -f "$exclude" ]]; then
    mkdir -p "$copy/.git/info"
    cp "$exclude" "$copy/.git/info/exclude"
fi

# Every branch, not only the current one: the base of the diff may hold commits not pushed yet.
git -C "$copy" fetch -q --prune --update-head-ok "$repo" HEAD '+refs/heads/*:refs/heads/*' '+refs/remotes/*:refs/remotes/*'
if branch="$(git -C "$repo" symbolic-ref -q HEAD)"; then
    git -C "$copy" symbolic-ref HEAD "$branch"
else
    git -C "$copy" update-ref --no-deref HEAD "$(git -C "$repo" rev-parse HEAD)"
fi
# Every .git, not only the top one: a worktree kept inside the repo has its own pointer to it.
skip=(--exclude node_modules --exclude .git)
# Claude Code keeps whole worktrees there; a repo that tracks files in it keeps them.
[[ -n "$(git -C "$repo" ls-files .claude/worktrees)" ]] || skip+=(--exclude /.claude/worktrees)
# Only the path goes to stdout. 24 means a file went away while rsync ran: the author is working.
# The exit is spelled out because in macOS's bash 3.2 a failed [[ ]] does not stop a `set -e` script.
rc=0
rsync -a --delete "${skip[@]}" "$repo/" "$copy/" >&2 || rc=$?
if [[ $rc -ne 0 && $rc -ne 24 ]]; then
    echo "rsync failed ($rc): $copy is incomplete" >&2
    exit "$rc"
fi
git -C "$copy" reset -q
echo "$copy"
