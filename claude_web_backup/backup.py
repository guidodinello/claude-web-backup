"""Nightly backup pipeline: mirror every project (across accounts/orgs) to disk.

Env-driven so it runs unattended (systemd timer, cron, etc.):

- ``CLAUDE_BACKUP_TOKEN_<SLUG>`` — one per account to back up, e.g.
  ``CLAUDE_BACKUP_TOKEN_PERSONAL``, ``CLAUDE_BACKUP_TOKEN_WORK``.
- ``CLAUDE_BACKUP_DIR`` — output root (default ``./claude-backup``, also if it's blank).
- ``CLAUDE_BACKUP_PRUNE`` — set to a truthy value (``1``/``true``/``yes``/``on``) to enable
  pruning on every run, same effect as ``--prune``.

Layout written, under ``{out}/{account_slug}/``:

- ``{project_slug}/{project.md,docs/,conversations/,files/}``, one per project
  (``client.projects.pull_all``).
- ``conversations/``: standalone (non-project) chats, pulled account-wide across every
  chat-capable org (``client.conversations.pull_standalone``).
- ``memory/{org_id}/...``: Claude.ai's per-entry memory files, such as profile, topics,
  people and per-project entries (``client.memory.pull``).

By default this mirrors ``pull_all``'s accumulate-only semantics — it overwrites but never
deletes, so the backup only ever grows. Pass ``--prune``/``CLAUDE_BACKUP_PRUNE=1`` to also
delete local files/directories removed on the web (claude-client does the deleting; see its
manifest-based pruning).

A failing account, project or single item is reported and skipped rather than aborting the
whole run, but any failure makes the process exit non-zero: a silent backup is worse than
none. A project that failed is first pulled once more, on its own (``client.projects.pull``).
Failures come from the client's ``not_saved`` lists, plus any error that stopped an account, or
the whole run, or its snapshot.

The snapshot (``scripts/commit-backup.sh``: a commit, and a push to the mirror if there is one)
is part of the run: if it can't be made, the run failed. With pruning on, the git history is
what makes a deletion recoverable. A failed run still commits what it did save, as partial. A
good one commits with ``--commit``, which the systemd unit passes.

Every failed run ends in one desktop notification. If this module showed it, the exit code is
``80``. The unit's ``ExecStopPost`` (``scripts/notify-unreported.sh``) speaks for every other
failed run: it never started, it was cut short, or its own notification didn't work.
"""

import argparse
import errno
import fcntl
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from functools import partial
from http import HTTPStatus
from pathlib import Path

from claude_client import (
    AccountPullResult,
    AuthError,
    ClaudeClient,
    ForbiddenError,
    ItemKind,
    NotSaved,
    ProjectPullResult,
    ProjectSyncResult,
    PullReport,
    Unrendered,
)
from curl_cffi.requests.exceptions import RequestException
from logger import get_logger, init_logging

logger = get_logger(__name__)

_TOKEN_PREFIX = "CLAUDE_BACKUP_TOKEN_"
_DEFAULT_OUT_DIR = "./claude-backup"
_PRUNE_ENV = "CLAUDE_BACKUP_PRUNE"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
# Covers transient network conditions (DNS not up yet, connection refused, timeouts) —
# e.g. the systemd timer firing at boot before the network is actually online.
_MAX_ATTEMPTS = 4
_INITIAL_BACKOFF_SECONDS = 5.0
# A project that failed is pulled once more, on its own, after this wait.
_PROJECT_RETRY_BACKOFF_SECONDS = 10.0
# The disk itself is unusable. With `_stops_account`, a copy of claude-client's `stops_run`
# (in its `_outcome.py`, which isn't public): keep the two alike.
_UNUSABLE_DISK = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE}
)

# Found from this file, not from the working directory: uv installs this project in editable
# mode, so __file__ is inside the checkout that has the script.
_COMMIT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "commit-backup.sh"
# The notification is one argument of notify-send, and Linux limits how long that can be. The
# log always has the full list.
_MAX_NOTIFIED_FAILURES = 10

# What commit-backup.sh's exit codes mean, in our own words: git's can hold a file name, which
# is a chat's title, so they stay in the log. Any other code is _SNAPSHOT_NOT_RUN, or
# _SNAPSHOT_KILLED if it's a signal.
_COMMIT_FAILED = "snapshot: the commit failed, so tonight's changes are not in the history"
_PUSH_FAILED = "mirror: the push failed or took too long, so the second copy is out of date"
_SNAPSHOT_FAILURES = {
    0: [],
    3: [_COMMIT_FAILED],
    4: [_PUSH_FAILED],
    5: [_COMMIT_FAILED, _PUSH_FAILED],
}
_SNAPSHOT_NOT_RUN = "snapshot: commit-backup.sh could not run, so nothing was committed"
# It may have been killed before the commit, or after it, during the push.
_SNAPSHOT_KILLED = "snapshot: commit-backup.sh was killed, so it may not be complete; see the log"

_EXIT_FAILED = 1
# Failed, and the user has seen why. notify-unreported.sh has the same number. Not 1 or 2: uv,
# argparse and a crash of Python use those, and nobody has notified then.
_EXIT_FAILED_AND_NOTIFIED = 80

# The account-level folders next to the project folders. A project literally named
# "Conversations" would collide with the first one (claude-client's slug resolver has no
# reserved-name list): a known, accepted edge case.
_CONVERSATIONS_DIR = "conversations"
_MEMORY_DIR = "memory"
# claude-client saves conversation images under `attachments/` in a conversations dir.
_ATTACHMENTS_DIR = "attachments"

# The client's records of what it pulled. Every account's folder has one of them.
_CLIENT_RECORDS = (".claude-pull-manifest.json", ".claude-pull-orgs.json")
# What claude-client writes to before renaming it into place. A killed run leaves it behind.
_LEFTOVERS = frozenset({".claude-pull.part", ".claude-pull-manifest.json.tmp"})
# Folders inside an account's folder that can have a record too. One of them in the backup folder
# means that CLAUDE_BACKUP_DIR points inside a backup, not at it.
_INNER_DIRS = frozenset({"docs", "files", _CONVERSATIONS_DIR, _MEMORY_DIR})
_NOT_A_BACKUP = (
    "the backup folder has other things in it and no earlier backup, so nothing was saved. "
    "Set CLAUDE_BACKUP_DIR to your backup, or to a new or empty folder."
)
# An account's folder has its name, so one named like those would not count as an account's.
_RESERVED_NAME = (
    "no account can be named {0}, so nothing was saved. Rename CLAUDE_BACKUP_TOKEN_{1}, and "
    "the {0} folder in the backup folder if there is one, to the same new name (the folder's "
    "in lowercase)."
)

# The pull statuses that mean the local file matches the web.
_SAVED_STATUSES = frozenset({"created", "updated", "unchanged"})


class Commit(Enum):
    """When a run commits what it saved."""

    NEVER = auto()
    IF_FAILED = auto()
    ALWAYS = auto()


@dataclass
class Account:
    slug: str
    token: str


@dataclass
class BackupReport:
    """What happened to one account.

    The client's own reports are stored as each call returns, so an error in a later call
    doesn't hide what failed in an earlier one. `failures` is written from them at the end.
    """

    # What pull_all returned, and by uuid the projects that were then pulled again on their own.
    projects: AccountPullResult = field(default_factory=AccountPullResult)
    retried: dict[str, ProjectPullResult] = field(default_factory=dict)
    standalone: PullReport = field(default_factory=PullReport)
    memory: PullReport = field(default_factory=PullReport)
    backed_up: list[str] = field(default_factory=list)
    # One line per item in a `not_saved` list (an organization only once, however many pulls
    # list it), plus the error that stopped the account, if any.
    failures: list[str] = field(default_factory=list)

    @property
    def project_results(self) -> list[ProjectPullResult]:
        """One per project: what the retry got, if there was one that returned.

        Also one for each deleted project whose folder a prune couldn't remove: it was not
        backed up (`deleted_on_web`).
        """
        return [self.retried.get(result.uuid, result) for result in self.projects.projects]

    @property
    def pruned(self) -> list[str]:
        """Folders the client deleted because their project is gone from the web."""
        return self.projects.deleted

    @property
    def unrendered(self) -> list[Unrendered]:
        """What is incomplete or out of place on disk though nothing failed.

        A chat is only listed by the pull that rendered it, so a retry doesn't replace what the
        first one listed. A project file is listed by both.
        """
        found = [
            *self.projects.unrendered,
            *(item for result in self.retried.values() for item in result.unrendered),
            *self.standalone.unrendered,
            *self.memory.unrendered,
        ]
        return list(dict.fromkeys(found))

    @property
    def standalone_conversations(self) -> int:
        """Conversations saved in `standalone`, excluding its `attachments/...` keys."""
        return sum(
            1
            for key, status in self.standalone.items()
            if status in _SAVED_STATUSES and not key.startswith(f"{_ATTACHMENTS_DIR}/")
        )

    @property
    def memory_files(self) -> int:
        return sum(1 for status in self.memory.values() if status in _SAVED_STATUSES)

    @property
    def ok(self) -> bool:
        return not self.failures


def load_accounts() -> list[Account]:
    """Read one Account per CLAUDE_BACKUP_TOKEN_<SLUG> env var, sorted by slug."""
    accounts = []
    for key, value in os.environ.items():
        if key.startswith(_TOKEN_PREFIX) and value:
            slug = key[len(_TOKEN_PREFIX) :].lower()
            accounts.append(Account(slug=slug, token=value))
    return sorted(accounts, key=lambda a: a.slug)


def _is_error_answer(exc: RequestException) -> bool:
    """True if claude.ai answered with an error status, unlike a connection that failed."""
    status = getattr(exc.response, "status_code", None)
    return isinstance(status, int) and status >= HTTPStatus.BAD_REQUEST


def _retry_with_backoff[T](fn: Callable[[], T], *, on_error_answer: bool = True) -> T:
    """Retry `fn` with exponential backoff on transient network errors.

    An error status is retried too, unless `on_error_answer` is False. AuthError isn't a
    RequestException, so it isn't retried — an expired token won't magically become valid on
    the next attempt.
    """
    delay = _INITIAL_BACKOFF_SECONDS
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return fn()
        except RequestException as exc:
            if attempt == _MAX_ATTEMPTS or (_is_error_answer(exc) and not on_error_answer):
                raise
            # Not `exc` itself: the account's own error is logged in full if it gives up.
            logger.warning(
                "Network error on attempt %d/%d (retrying in %.0fs): %s",
                attempt,
                _MAX_ATTEMPTS,
                delay,
                type(exc).__name__,
            )
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")


def _retry_failed_projects(client: ClaudeClient, report: BackupReport, *, prune: bool) -> None:
    """Pull each project that failed once more, on its own.

    Only a project that isn't `ok` asks for it, not a single chat or doc in `not_saved`:
    those are tried again by the next run. A retry that returns replaces the first result, and
    one that raises leaves it, so the project is still reported. What stops an account raises
    from here too.
    """
    failed = [result for result in report.projects.projects if not result]
    if not failed:
        return

    logger.warning(
        "%d project(s) failed, retrying each once: %s",
        len(failed),
        "; ".join(
            f"{_project_folder(result)} ({item.reason})"
            for result in failed
            for item in result.not_saved
            if item.kind is ItemKind.PROJECT
        ),
    )
    time.sleep(_PROJECT_RETRY_BACKOFF_SECONDS)
    for position, first in enumerate(failed):
        pull = partial(_pull_project, client, first, prune=prune)
        try:
            # Only the first one waits for the network: an outage still gets the wait, and many
            # projects that keep failing don't each take as long. An error answer about one
            # project isn't the network, so it gets one attempt.
            if position == 0:
                pulled = _retry_with_backoff(pull, on_error_answer=False)
            else:
                pulled = pull()
        except Exception as exc:  # one project's error: its first result stands
            if _stops_account(exc):
                raise
            item = NotSaved.from_error(ItemKind.PROJECT, first.uuid, first.name, exc)
            logger.warning("Retry of %s failed: %s", _project_folder(first), item.reason)
        else:
            report.retried[first.uuid] = replace(
                first,
                ok=not pulled.project.not_saved,  # false if its project.md failed again
                error=None,
                docs=pulled.docs,
                conversations=pulled.conversations,
                files=pulled.files,
                project=pulled.project,
            )


def _stops_account(exc: Exception) -> bool:
    """True for what isn't about one project: an expired token, a Cloudflare block, an
    unusable disk or running out of memory."""
    if isinstance(exc, ForbiddenError):
        return False
    # A network error is an OSError too, with an errno that means something else.
    if isinstance(exc, OSError) and not isinstance(exc, RequestException):
        return exc.errno in _UNUSABLE_DISK
    return isinstance(exc, (AuthError, MemoryError))


def _pull_project(
    client: ClaudeClient, first: ProjectPullResult, *, prune: bool
) -> ProjectSyncResult:
    """Pull one project into the folder pull_all gave it, with a client of its organization."""
    return client.scoped(first.org_id).projects.pull(first.uuid, first.path, prune=prune)


def _project_folder(result: ProjectPullResult) -> str:
    """The project's folder name: unlike its name, no two projects share it."""
    return result.path.name if result.path else result.name


def _pull_account(
    client: ClaudeClient, out_dir: Path, report: BackupReport, *, prune: bool
) -> None:
    """Pull everything in the account, storing each result in `report` as soon as it's known."""
    report.projects = _retry_with_backoff(lambda: client.projects.pull_all(out_dir, prune=prune))
    _retry_failed_projects(client, report, prune=prune)
    report.standalone = _retry_with_backoff(
        lambda: client.conversations.pull_standalone(out_dir / _CONVERSATIONS_DIR, prune=prune)
    )
    report.memory = _retry_with_backoff(
        lambda: client.memory.pull(out_dir / _MEMORY_DIR, prune=prune)
    )


def backup_account(account: Account, out_root: str | Path, *, prune: bool = False) -> BackupReport:
    """Back up every project, every standalone conversation and the memory files of this account.

    An item that fails is isolated by the client, which lists it in `not_saved`. An error it
    raises instead (an expired token, a full disk, a failed listing) stops the account here:
    the calls after it are skipped, and what the earlier ones reported is still in the report.
    """
    report = BackupReport()

    client = ClaudeClient(account.token)
    try:
        _pull_account(client, Path(out_root) / account.slug, report, prune=prune)
    except AuthError as exc:
        logger.error("Account '%s': auth failed: %s", account.slug, exc)
        report.failures.append(f"{account.slug}: {exc}")
    except Exception as exc:
        logger.exception("Account '%s': backup failed: %s", account.slug, exc)
        report.failures.append(f"{account.slug}: {exc}")

    _add_outcomes(account.slug, report)
    return report


def _missed_organizations(report: BackupReport) -> list[NotSaved]:
    """The organizations that a pull skipped, once each.

    All the pulls are asked: an organization that lost chat is only listed by those that
    already know it, from their record or its memory folder, even if nothing of it was saved.
    """
    pulls = [report.projects.orgs, report.standalone, report.memory]
    missed = {
        item.id: item
        for pull in pulls
        for item in pull.not_saved
        if item.kind is ItemKind.ORGANIZATION
    }
    return list(missed.values())


def _add_outcomes(account_slug: str, report: BackupReport) -> None:
    """Fill `backed_up` and `failures` from the client's reports, and log what they say."""
    results = report.project_results
    # A skipped organization isn't about one folder. It goes before the items, because a long
    # notification is cut at the end.
    report.failures += [f"{account_slug}: {item}" for item in _missed_organizations(report)]
    if not results and report.ok:
        logger.warning("Account '%s': no projects found in any chat-capable org", account_slug)

    for result in results:
        label = f"{account_slug}/{_project_folder(result)}"
        report.failures += [f"{label}: {item}" for item in result.not_saved]
        # A deleted project whose folder stayed is `ok`, but nothing of it was pulled.
        if result and not result.deleted_on_web:
            report.backed_up.append(label)
            missing = len(result.not_saved)
            logger.info("Backed up %s%s", label, f", except {missing} item(s)" if missing else "")

    for folder, pulled in (
        (_CONVERSATIONS_DIR, report.standalone),
        (_MEMORY_DIR, report.memory),
    ):
        report.failures += [
            f"{account_slug}/{folder}: {item}"
            for item in pulled.not_saved
            if item.kind is not ItemKind.ORGANIZATION
        ]

    if report.pruned:
        logger.info(
            "Account '%s': pruned %d project folder(s) gone from the web: %s",
            account_slug,
            len(report.pruned),
            ", ".join(report.pruned),
        )
    if report.unrendered:
        # Not a failure. The client has already logged each one.
        logger.info(
            "Account '%s': %d item(s) incomplete or out of place on disk, listed above",
            account_slug,
            len(report.unrendered),
        )


def _notify(message: str) -> bool:
    """Show a desktop notification. False if it wasn't shown, e.g. without a desktop."""
    # SubprocessError covers TimeoutExpired: a hung notify-send (e.g. right after resume,
    # before the desktop session is responsive) must not crash the run. ValueError is a
    # message that can't be an argument (a null byte, half an emoji).
    command = ["notify-send", "Claude backup failed", message]
    try:
        subprocess.run(command, check=True, timeout=5)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # Not `exc` itself: it can hold the whole message, which is already in the log.
        logger.warning("Could not show the desktop notification: %s", type(exc).__name__)
        return False
    return True


def _notification(failures: list[str]) -> str:
    """The failures, one per line, cut to what fits in a notification."""
    lines = [f"{len(failures)} failure(s):", *failures[:_MAX_NOTIFIED_FAILURES]]
    if len(failures) > _MAX_NOTIFIED_FAILURES:
        lines.append(f"and {len(failures) - _MAX_NOTIFIED_FAILURES} more, see the log")
    return "\n".join(lines)


def _snapshot(out_dir: Path, failure_count: int) -> list[str]:
    """Commit what the run saved and push it to the mirror. Returns what failed, if anything.

    Whether a failed run saved anything is read from git by the script, not from the reports: a
    token that dies midway leaves files on disk and no report.
    """
    env = {**os.environ, "CLAUDE_BACKUP_DIR": str(out_dir.resolve())}
    command = [str(_COMMIT_SCRIPT)]
    if failure_count:
        command += ["--partial", f"{failure_count} failure(s)"]
    # No timeout: a first commit is large. The script limits the push, and the unit the night.
    try:
        code = subprocess.run(command, env=env, check=False).returncode
    except OSError as exc:
        logger.error("Could not run %s: %s", _COMMIT_SCRIPT, exc)
        return [_SNAPSHOT_NOT_RUN]
    if code:
        logger.error("%s exited with %d", _COMMIT_SCRIPT, code)
    if code < 0:  # subprocess's way to say that a signal ended it
        return [_SNAPSHOT_KILLED]
    return _SNAPSHOT_FAILURES.get(code, [_SNAPSHOT_NOT_RUN])


def run_backup(
    out_dir: str | Path | None = None,
    *,
    prune: bool = False,
    commit: Commit = Commit.NEVER,
) -> int:
    """Back up every configured account. Returns a process exit code.

    Whatever fails ends here, in one notification: the pull, the snapshot, or what kept them
    from starting.
    """
    failures = _failures_of_run(out_dir, prune=prune, commit=commit)
    if not failures:
        return 0
    return _EXIT_FAILED_AND_NOTIFIED if _notify(_notification(failures)) else _EXIT_FAILED


def _failures_of_run(out_dir: str | Path | None, *, prune: bool, commit: Commit) -> list[str]:
    """Do the whole run. Returns one line per failure, already logged."""
    # Before touching the disk: without the unit's env file there are no tokens, but no
    # CLAUDE_BACKUP_DIR either, and the default folder isn't where the backup is.
    accounts = load_accounts()
    if not accounts:
        failure = (
            "No accounts configured. Set CLAUDE_BACKUP_TOKEN_<SLUG> for each account to back up."
        )
        logger.error(failure)
        return [failure]
    reserved = [
        _RESERVED_NAME.format(a.slug, a.slug.upper()) for a in accounts if a.slug in _INNER_DIRS
    ]
    if reserved:
        for failure in reserved:
            logger.error(failure)
        return reserved

    # A copy made with --out: it is never committed, so it may go into any folder.
    one_off = bool(out_dir) and commit is Commit.NEVER
    out_dir = Path(out_dir or _default_out_dir())
    try:
        lock = _lock(out_dir)
    except BlockingIOError:
        failure = (
            "another backup is running on the same folder, so this one stopped without saving "
            "anything. Run it again when the other one ends."
        )
        logger.error("%s: %s", out_dir, failure)
        return [failure]
    except OSError as exc:
        logger.error("Can't use the backup folder: %s", exc)
        return [f"can't use the backup folder: {exc.strerror}"]
    try:
        # Before anything is written: the pull's own records would make the next run accept
        # the folder.
        if not one_off and not _is_backup_folder(out_dir):
            logger.error("%s: %s", out_dir, _NOT_A_BACKUP)
            return [_NOT_A_BACKUP]
        if commit is not Commit.NEVER:  # else there is no snapshot to keep them out of
            _delete_leftovers(out_dir)
        return _pull_and_commit(accounts, out_dir, prune=prune, commit=commit)
    finally:
        os.close(lock)


def _lock(out_dir: Path) -> int:
    """Make sure no other run works on `out_dir` until the returned descriptor is closed.

    Two at once can save one chat's text under another's name. Raises BlockingIOError if there is
    another. The lock is on the folder itself, so it leaves no file behind, and it's the kernel's:
    it ends with this process, however that happens. What this process starts doesn't inherit
    the descriptor, so a push that is stuck can't keep it.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    folder = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(folder)
        raise
    return folder


def _is_backup_folder(out_dir: Path) -> bool:
    """True if an account was backed up here before, or there is nothing here yet.

    The commit takes everything in the folder, so a wrong CLAUDE_BACKUP_DIR would put all of it
    in a history, and maybe on the mirror. A `.git` proves nothing: it could be any repo.
    """
    # An account's memory folder has a folder with a record for each organization, so it
    # would pass for a backup.
    resolved = out_dir.resolve()
    if resolved.name == _MEMORY_DIR and any(
        _is_there(resolved.parent / record) for record in _CLIENT_RECORDS
    ):
        return False
    if any(_has_record(path) for path in out_dir.iterdir() if path.name not in _INNER_DIRS):
        return True
    return all(_holds_nothing(path) for path in out_dir.iterdir() if path.name != ".git")


def _is_there(path: Path) -> bool:
    """True if there is an entry by that name. Raises if that can't be told.

    For a check whose "no" lets the run write. `exists` and `is_file` answer "no" for any error.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _has_record(folder: Path) -> bool:
    try:
        return any((folder / record).is_file() for record in _CLIENT_RECORDS)
    except PermissionError:  # like the lost+found at the root of a disk
        return False


def _holds_nothing(path: Path) -> bool:
    """True for a leftover, or a folder with only folders and leftovers in it."""
    try:
        if path.is_symlink():
            return False
        if path.is_dir():
            return all(map(_holds_nothing, path.iterdir()))
        return _is_leftover(path)
    except PermissionError:  # what can't be looked into isn't known to be empty
        return False


def _is_leftover(path: Path) -> bool:
    return path.name in _LEFTOVERS and path.is_file() and not path.is_symlink()


def _delete_leftovers(out_dir: Path) -> None:
    """Delete what a killed run left half written, so that it isn't committed.

    Only a run that holds the lock writes here, so none of it is in use. Deleting also takes
    out of the history one that was committed before.
    """
    deleted = 0
    for folder, subfolders, names in os.walk(out_dir):  # it doesn't follow links
        if ".git" in subfolders:
            subfolders.remove(".git")
        for path in (Path(folder, name) for name in _LEFTOVERS.intersection(names)):
            if not _is_leftover(path):
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("Could not delete a half written file: %s", exc.strerror)
            else:
                deleted += 1
    if deleted:
        # Not where: a folder's name is a project's.
        logger.info("Deleted %d file(s) that an earlier run left half written.", deleted)


def _pull_and_commit(
    accounts: list[Account], out_dir: Path, *, prune: bool, commit: Commit
) -> list[str]:
    """Pull every account, then make the snapshot. Returns one line per failure, logged."""
    if prune:
        logger.info("Prune enabled: items removed on the web will be deleted locally.")

    reports = [backup_account(account, out_dir, prune=prune) for account in accounts]

    not_saved = [failure for report in reports for failure in report.failures]
    if not_saved:
        logger.error("%d failure(s) in the pull:\n%s", len(not_saved), "\n".join(not_saved))

    not_committed: list[str] = []
    if commit is Commit.ALWAYS or (commit is Commit.IF_FAILED and not_saved):
        not_committed = _snapshot(out_dir, len(not_saved))
        for failure in not_committed:
            logger.error(failure)

    # The snapshot goes first because a long notification is cut at the end.
    failures = [*not_committed, *not_saved]
    if failures:
        return failures

    logger.info(
        "Backup complete: %d project(s), %d standalone conversation(s), %d memory file(s) "
        "across %d account(s).",
        sum(len(report.backed_up) for report in reports),
        sum(report.standalone_conversations for report in reports),
        sum(report.memory_files for report in reports),
        len(accounts),
    )
    return []


def _default_out_dir() -> str:
    """$CLAUDE_BACKUP_DIR, unless it's blank: as a path that would be the working directory,
    which for the systemd unit is the checkout of this (public) repo."""
    configured = os.getenv("CLAUDE_BACKUP_DIR", "")
    return configured if configured.strip() else _DEFAULT_OUT_DIR


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _TRUTHY


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-backup",
        description="Back up every Claude.ai project across all configured accounts to disk.",
    )
    parser.add_argument(
        "--out",
        metavar="DIR",
        help="Output directory (default: $CLAUDE_BACKUP_DIR or ./claude-backup)",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help=(
            "Delete local files/directories removed on the web (off by default; "
            f"also enabled by {_PRUNE_ENV}=1)"
        ),
    )
    committing = parser.add_mutually_exclusive_group()
    committing.add_argument(
        "--commit",
        action="store_true",
        help=(
            "Also commit a run without failures. The systemd unit passes it. Without it, only a "
            "run with failures commits what it saved."
        ),
    )
    committing.add_argument(
        "--no-commit",
        action="store_true",
        help=(
            "Don't commit what was saved if the run fails, to inspect it first. Implied by --out."
        ),
    )
    return parser


def main() -> None:
    init_logging()
    parser = _build_parser()
    args = parser.parse_args()
    prune = args.prune or _env_flag(_PRUNE_ENV)
    commit = Commit.ALWAYS if args.commit else Commit.IF_FAILED
    # --out is a one-off copy: it must not become a git repo, or be pushed to the mirror.
    if args.no_commit or args.out is not None:
        if args.commit:
            parser.error("--commit can't be used with --out, which never commits")
        commit = Commit.NEVER
    raise SystemExit(run_backup(args.out, prune=prune, commit=commit))


if __name__ == "__main__":
    main()
