#!/usr/bin/env bash
# Commit the latest backup snapshot to the backup's own git repo.
#
#   commit-backup.sh                  After a good run (systemd ExecStartPost, which only
#                                     runs after exit 0). Commits even if nothing changed.
#   commit-backup.sh --partial NOTE   After a run with failures (claude-backup itself calls
#                                     it). Commits what was saved, with NOTE in the message,
#                                     or nothing at all if nothing changed on disk.
#
# Best-effort: any git failure is logged but never fails the caller, so the
# service result reflects the backup itself, not the commit step. Only being told to do
# something wrong fails: bad arguments, or a backup folder that is this repo's checkout.
set -uo pipefail

NOTE=""
if [ "$#" -gt 0 ]; then
    if [ "$#" -ne 2 ] || [ "$1" != "--partial" ] || [ -z "$2" ]; then
        echo "usage: $0 [--partial NOTE]" >&2
        exit 2
    fi
    NOTE="$2"
fi

# Blank counts as unset, like in backup.py.
BACKUP_DIR="${CLAUDE_BACKUP_DIR:-}"
[ -n "${BACKUP_DIR//[[:space:]]/}" ] || BACKUP_DIR="./claude-backup"

# This repo is public, and `git add -A` here would commit private chats and unfinished edits
# to it. -ef compares the folders themselves, so a symlink or a ".." doesn't get around it.
if [ "$BACKUP_DIR" -ef "$(dirname "${BASH_SOURCE[0]}")/.." ]; then
    echo "error: refusing to commit: the backup folder ($BACKUP_DIR) is the checkout of claude-web-backup; set CLAUDE_BACKUP_DIR to another folder" >&2
    exit 1
fi

# Optional second copy: a bare git repo on another disk (e.g. a USB HDD). Pushed to
# when present; skipped with a log line when the disk isn't mounted. Never created
# here, so an unmounted mountpoint can't silently become a mirror on the local disk.
MIRROR="${CLAUDE_BACKUP_MIRROR:-}"

no_snapshot() {
    echo "commit: the run failed and nothing changed on disk; no snapshot made"
}

# Every step returns explicitly: without that, a failed `git add` would be followed by an
# empty commit that looks like a good snapshot, and a failed `git init` would leave git
# working on whatever repo the backup folder is inside of.
commit_backup() {
    local message
    message="backup $(date +%Y-%m-%dT%H:%M:%S%z)"
    if [ ! -d "$BACKUP_DIR/.git" ]; then
        mkdir -p "$BACKUP_DIR" || return 1
        git -C "$BACKUP_DIR" init -q || return 1
    fi
    git -C "$BACKUP_DIR" add -A || return 1

    if [ -z "$NOTE" ]; then
        git -C "$BACKUP_DIR" commit --allow-empty -m "$message"
        return
    fi
    git -C "$BACKUP_DIR" diff --cached --quiet
    case $? in
        0)
            no_snapshot
            # The mirror may still miss an earlier snapshot, if there is any.
            git -C "$BACKUP_DIR" rev-parse --quiet --verify HEAD >/dev/null || exit 0
            ;;
        1) git -C "$BACKUP_DIR" commit -m "$message (partial: $NOTE)" ;;
        *) return 1 ;;
    esac
}

push_mirror() {
    [ -n "$MIRROR" ] || return 0
    if [ ! -f "$MIRROR/HEAD" ]; then
        echo "mirror: $MIRROR not reachable (disk not mounted?); skipping, next run catches up" >&2
        return 0
    fi
    git -C "$BACKUP_DIR" push --quiet "$MIRROR" HEAD:refs/heads/main &&
        echo "mirror: pushed to $MIRROR"
}

if [ -n "$NOTE" ] && [ ! -d "$BACKUP_DIR" ]; then
    no_snapshot
    exit 0
fi
if ! commit_backup; then
    echo "warning: failed to commit the backup snapshot (see output above); the files are on disk, uncommitted" >&2
fi
if ! push_mirror; then
    echo "warning: failed to push backup to mirror $MIRROR; local backup is fine" >&2
fi
