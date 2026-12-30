#!/usr/bin/env bash
# Commit the latest backup snapshot to the backup's own git repo, and push it to the mirror.
#
#   commit-backup.sh                  After a good run. Commits even if nothing changed.
#   commit-backup.sh --partial NOTE   After a run with failures. Commits what was saved, with
#                                     NOTE in the message, or nothing at all if nothing
#                                     changed on disk.
#
# claude-backup calls it and turns the exit code into a failure of the night, so a snapshot
# that wasn't made never looks fine (`_SNAPSHOT_FAILURES` in backup.py):
#
#   0      Fine. That includes a mirror whose disk isn't mounted, and nothing to commit.
#   1, 2   Told to do something wrong: the backup folder is this repo's checkout, or bad
#          arguments.
#   3      The commit failed. The files are on disk, uncommitted.
#   4      The push to the mirror was tried and failed. The commit is fine.
#   5      Both failed.
#
# The history must hold what is in the folder, whatever git is set to on this machine, so git's
# global and system settings and ignore files don't apply here. Two things still use them: who the
# commit is by, and the push to the mirror, which may need `safe.directory` or credentials.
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
# A disk that stops answering must not keep tonight's run alive until tomorrow's.
PUSH_TIMEOUT="${CLAUDE_BACKUP_PUSH_TIMEOUT:-30m}"

COMMIT_FAILED=3
PUSH_FAILED=4
BOTH_FAILED=5

# Git as if this machine had no settings of its own: an ignore file of the user's could leave
# files out of the history, line ending and filter settings could change them, and signing or a
# global hook could stop the commit. A git older than 2.32 doesn't know GIT_CONFIG_GLOBAL and
# still reads the global file. There the `-c` options override three settings of it, and nothing
# else: the ignore file, the attributes file and commit signing. A global `core.hooksPath` or
# `core.autocrlf` still applies.
isolated_git() {
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_ATTR_NOSYSTEM=1 \
        git -c core.excludesFile=/dev/null -c core.attributesFile=/dev/null \
        -c commit.gpgSign=false "$@"
}

# Only ever the backup's own repo. Left to find it, git would look in the parent folders if
# this one is missing or damaged, and could commit and push the repo the backup is inside of.
backup_git() {
    isolated_git -C "$BACKUP_DIR" --git-dir=.git --work-tree=. "$@"
}

# A setting of this machine, as the backup's repo sees it, so that an `includeIf` applies.
machine_config() {
    git -C "$BACKUP_DIR" --git-dir=.git config "$@"
}

# Sets `identity` to the options that give the commit the author it would have had with all of
# the machine's settings. Without any, git fails or guesses, as it did before.
read_identity() {
    local key value
    identity=()
    for key in user.name user.email author.name author.email committer.name committer.email; do
        if value="$(machine_config --get "$key")"; then
            identity+=(-c "$key=$value")
        fi
    done
    # This one forbids the guess.
    if value="$(machine_config --type=bool --get user.useConfigOnly)"; then
        identity+=(-c "user.useConfigOnly=$value")
    fi
}

no_snapshot() {
    echo "commit: the run failed and nothing changed on disk; no snapshot made"
}

# Every step returns explicitly: without that, a failed `git add` would be followed by an
# empty commit that looks like a good snapshot.
commit_backup() {
    local message
    message="backup $(date +%Y-%m-%dT%H:%M:%S%z)"
    if [ ! -d "$BACKUP_DIR/.git" ]; then
        mkdir -p "$BACKUP_DIR" || return 1
        isolated_git -C "$BACKUP_DIR" -c init.defaultBranch=main init -q || return 1
    fi
    backup_git add -A || return 1
    read_identity
    # An empty array is "unbound" to `set -u` in an old bash, hence the `+`.
    local commit=(backup_git ${identity[@]+"${identity[@]}"} commit)

    if [ -z "$NOTE" ]; then
        "${commit[@]}" --allow-empty -m "$message"
        return
    fi
    backup_git diff --cached --quiet
    case $? in
        0) no_snapshot ;;
        1) "${commit[@]}" -m "$message (partial: $NOTE)" ;;
        *) return 1 ;;
    esac
}

# Runs even if tonight has no commit: the mirror may still miss an earlier one.
push_mirror() {
    [ -n "$MIRROR" ] || return 0
    if [ ! -f "$MIRROR/HEAD" ]; then
        echo "mirror: $MIRROR not reachable (disk not mounted?); skipping, next run catches up" >&2
        return 0
    fi
    # No commit yet, so nothing to push. If that's because the commit failed, it was reported.
    backup_git rev-parse --quiet --verify HEAD >/dev/null 2>&1 || return 0
    # Not backup_git: `timeout` can only run a program, not a function.
    timeout --kill-after=30s "$PUSH_TIMEOUT" \
        git -C "$BACKUP_DIR" --git-dir=.git push --quiet "$MIRROR" HEAD:refs/heads/main &&
        echo "mirror: pushed to $MIRROR"
}

if [ -n "$NOTE" ] && [ ! -d "$BACKUP_DIR" ]; then
    no_snapshot
    exit 0
fi

result=0
if ! commit_backup; then
    echo "error: failed to commit the backup snapshot (see output above); the files are on disk, uncommitted" >&2
    result=$COMMIT_FAILED
fi
if ! push_mirror; then
    echo "error: failed to push the backup to the mirror $MIRROR, or it took longer than $PUSH_TIMEOUT; the local history isn't affected" >&2
    if [ "$result" -eq 0 ]; then result=$PUSH_FAILED; else result=$BOTH_FAILED; fi
fi
exit "$result"
