#!/bin/bash
# One working copy per thread, so two threads never write the same file (bot.py was overwritten by a stale copy on 2026-12-17).
#
#   tools/worktree.sh new NAME    make ../deye-grid-bot-wt/NAME on branch wt/NAME, from main
#   tools/worktree.sh list        every working copy and its branch
#   tools/worktree.sh sync NAME   bring main's newer commits into wt/NAME (git merge: nothing of either side is dropped)
#   tools/worktree.sh done NAME   merge wt/NAME into main (git merge, never a file copy), then remove the working copy
#
# Edit only inside your own working copy. Never copy a file from another folder (or /mnt/project-files) over one here:
# make the change in your copy, commit it, and let git merge it.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WT="$(dirname "$ROOT")/deye-grid-bot-wt"
cd "$ROOT"
cmd="${1:-list}"; name="${2:-}"
need() { [[ -n "$name" && "$name" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "give a short name: letters, digits, dashes"; exit 1; }; }
case "$cmd" in
  new)
    need; mkdir -p "$WT"
    git worktree add -b "wt/$name" "$WT/$name" main
    ln -s "$ROOT/.venv" "$WT/$name/.venv"          # same Python and packages; secrets (.env) stay only in the main folder
    echo "Work in $WT/$name. Commit there, then: tools/worktree.sh done $name";;
  list) git worktree list;;
  sync)
    need; git -C "$WT/$name" merge --no-edit main;;
  done)
    need
    [[ -z "$(git -C "$WT/$name" status --porcelain | grep -v " \.venv$")" ]] || { echo "$WT/$name has uncommitted changes: commit them first"; exit 1; }
    [[ "$(git branch --show-current)" == main ]] || { echo "the main folder is not on main"; exit 1; }
    if ! git merge --no-ff --no-edit "wt/$name"; then
      # refused (a release is running: the hook says so) or a conflict: leave main as it was, keep the working copy
      git merge --abort 2>/dev/null
      echo "not merged: main is unchanged and $WT/$name is kept. A release running: wait for it and run this again. A conflict: tools/worktree.sh sync '$name', resolve it in your copy, then done."
      exit 1
    fi
    git worktree remove "$WT/$name" && git branch -d "wt/$name"
    echo "wt/$name merged into main. Ship it with ./release.sh";;
  *) sed -n 2,10p "$0"; exit 1;;
esac
