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
none. Failures come from the client's ``not_saved`` lists, plus any error that stopped an
account, or the whole run, or its snapshot. A failed pull also disables ``--reconcile`` for
that run, since the manifests the sweep relies on may not reflect the web.

The snapshot (``scripts/commit-backup.sh``: a commit, and a push to the mirror if there is one)
is part of the run: if it can't be made, the run failed. With pruning on, the git history is
what makes a deletion recoverable. A failed run still commits what it did save, as partial. A
good one commits with ``--commit``, which the systemd unit passes.

Every failed run ends in one desktop notification. If this module showed it, the exit code is
``80``. The unit's ``ExecStopPost`` (``scripts/notify-unreported.sh``) speaks for every other
failed run: it never started, it was cut short, or its own notification didn't work.
"""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path, PurePosixPath

from claude_client import (
    AccountPullResult,
    AuthError,
    ClaudeClient,
    ItemKind,
    NotSaved,
    ProjectPullResult,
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
# pull_all() has no per-project retry entry point — it pulls every project in one call — so
# a per-project retry means re-running the whole account pull. Bounded to one extra pass:
# incremental pulls make re-running cheap for projects that already succeeded (unchanged
# docs/conversations are skipped), but a project still failing after this deserves surfacing
# in the failure report, not more silent retrying.
_PROJECT_RETRY_BACKOFF_SECONDS = 10.0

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

# --reconcile sweep: names claude-client's own manifest sidecar plus the one file it writes
# unconditionally (project.md is tracked in no manifest). Never touched by the sweep.
_MANIFEST_NAME = ".claude-pull-manifest.json"
_ALWAYS_KEEP = frozenset(
    {_MANIFEST_NAME, f"{_MANIFEST_NAME}.tmp", f"{_MANIFEST_NAME}.corrupt", ".git", "project.md"}
)
# Sanity tripwire (see _reconcile_account): refuse a sweep that looks like it's reacting to
# a partial/incorrect manifest rather than genuine web-side deletions.
_MAX_PRUNE_FRACTION = 0.2

# The standalone-conversations directory lives alongside project dirs at the account level
# but isn't itself a project, so it never appears in the account's project-slug manifest.
# Reserved so the sweep never rmtree's it wholesale — it's still swept internally against
# its own manifest, just like any project's docs/conversations subdir. A project literally
# named "Conversations" would collide with this reserved name (claude-client's slug
# resolver has no reserved-name list) — a known, accepted edge case, not engineered around.
#
# "memory" is reserved the same way, but the sweep never goes inside it: claude-client's
# memory pull keeps one manifest per org dir, keyed by remote path, and does its own
# pruning, so there's no orphan backlog for --reconcile to clean up there.
_CONVERSATIONS_DIR = "conversations"
_MEMORY_DIR = "memory"
_RESERVED_ACCOUNT_DIRS = frozenset({_CONVERSATIONS_DIR, _MEMORY_DIR})

# claude-client saves conversation images under `conversations/attachments/<conv_uuid>/`,
# recording each conversation's saved paths (relative to the conversations dir) in its
# manifest entry's `attachments` field.
_ATTACHMENTS_DIR = "attachments"
_ATTACHMENTS_KEY = "attachments"

# The pull statuses that mean the local file matches the web.
_SAVED_STATUSES = frozenset({"created", "updated", "unchanged"})
# How claude-client names a project's own file in its results.
_PROJECT_FILE = "project.md"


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
class ProjectOutcome:
    """One project after every pass: its last result, and what no pass could save."""

    result: ProjectPullResult
    not_saved: list[NotSaved]


@dataclass
class BackupReport:
    """What happened to one account.

    The client's own reports are stored as each call returns, so an error in a later call
    doesn't hide what failed in an earlier one. `failures` is written from them at the end.
    """

    # One per pull_all call that returned: the first, and the retry if there was one.
    project_passes: list[AccountPullResult] = field(default_factory=list)
    standalone: PullReport = field(default_factory=PullReport)
    memory: PullReport = field(default_factory=PullReport)
    backed_up: list[str] = field(default_factory=list)
    # One line per item in a `not_saved` list, plus the error that stopped the account, if any.
    failures: list[str] = field(default_factory=list)
    # Orphans removed by the --reconcile sweep, which is our own code.
    reconciled: list[str] = field(default_factory=list)

    @property
    def pruned(self) -> list[str]:
        """Folders the client deleted because their project is gone from the web.

        Only the pass that deletes one lists it, so every pass counts.
        """
        return list(dict.fromkeys(slug for p in self.project_passes for slug in p.deleted))

    @property
    def unrendered(self) -> list[Unrendered]:
        """What is incomplete or out of place on disk though nothing failed.

        A chat is only listed by the pass that rendered it, a project file by every pass.
        """
        found = [
            *(item for pulled in self.project_passes for item in pulled.unrendered),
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


def _retry_with_backoff[T](fn: Callable[[], T]) -> T:
    """Retry `fn` with exponential backoff on transient network errors.

    AuthError isn't a RequestException, so it isn't retried — an expired token
    won't magically become valid on the next attempt.
    """
    delay = _INITIAL_BACKOFF_SECONDS
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return fn()
        except RequestException as exc:
            if attempt == _MAX_ATTEMPTS:
                raise
            logger.warning(
                "Network error on attempt %d/%d (retrying in %.0fs): %s",
                attempt,
                _MAX_ATTEMPTS,
                delay,
                exc,
            )
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")


def _retry_failed_projects(
    client: ClaudeClient, out_dir: Path, first: AccountPullResult, *, prune: bool
) -> AccountPullResult | None:
    """Repeat the account pull once if a project failed. None if there was no need.

    Only a project that isn't `ok` asks for it, not a single chat or doc in `not_saved`:
    those are tried again by the next run. There's no way to pull just the failed subset, so
    this re-runs pull_all() in full. That is cheap for the projects that were fine, since the
    client's incremental pull skips unchanged docs and conversations.
    """
    failed = [result for result in first.projects if not result]
    if not failed:
        return None

    logger.warning(
        "%d project(s) failed, retrying the account pull once: %s",
        len(failed),
        "; ".join(
            f"{_project_folder(result)} ({item.reason})"
            for result in failed
            for item in result.not_saved
            if item.kind is ItemKind.PROJECT
        ),
    )
    time.sleep(_PROJECT_RETRY_BACKOFF_SECONDS)
    return _retry_with_backoff(lambda: client.projects.pull_all(out_dir, prune=prune))


def _project_folder(result: ProjectPullResult) -> str:
    """The project's folder name: unlike its name, no two projects share it."""
    return result.path.name if result.path else result.name


def _got_through(result: ProjectPullResult) -> bool:
    """True if the pull tried everything in the project. A failed project.md doesn't stop it."""
    if result.ok:
        return True
    failed = result.project.not_saved
    return bool(failed) and all(item.name == _PROJECT_FILE for item in failed)


def _saved_in(result: ProjectPullResult, item: NotSaved) -> bool:
    """True if `result` shows as saved, under the same name, an `item` an earlier pass couldn't.

    An image or a converted project file is saved under another name than it fails with, so for
    those this is False even if it was saved. That only leaves an extra failure in the list.
    """
    match item.kind:
        case ItemKind.PROJECT:
            report = result.project
        case ItemKind.DOC:
            report = result.docs
        case ItemKind.FILE:
            report = result.files
        case _:
            report = result.conversations
    return report.get(item.name) in _SAVED_STATUSES


def _merge_passes(passes: list[AccountPullResult]) -> list[ProjectOutcome]:
    """One outcome per project, by uuid: two projects can share a name.

    A later pass replaces an earlier one, also when a project was fine and then failed. If it
    stopped halfway through a project, it says nothing of the items it didn't reach, so what
    the earlier pass couldn't save is kept too, unless this one saved it.
    """
    merged: dict[str, ProjectOutcome] = {}
    for pulled in passes:
        for result in pulled.projects:
            not_saved = result.not_saved
            earlier = merged.get(result.uuid)
            if earlier and not _got_through(result):
                kept = [item for item in earlier.not_saved if not _saved_in(result, item)]
                # The same item can fail for another reason each time: it's still one failure.
                by_item = {(item.kind, item.id, item.name): item for item in [*kept, *not_saved]}
                not_saved = list(by_item.values())
            merged[result.uuid] = ProjectOutcome(result, not_saved)
    return list(merged.values())


def _pull_account(
    client: ClaudeClient, out_dir: Path, report: BackupReport, *, prune: bool
) -> None:
    """Pull everything in the account, storing each result in `report` as soon as it's known."""
    first = _retry_with_backoff(lambda: client.projects.pull_all(out_dir, prune=prune))
    report.project_passes.append(first)
    retried = _retry_failed_projects(client, out_dir, first, prune=prune)
    if retried is not None:
        report.project_passes.append(retried)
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


def _add_outcomes(account_slug: str, report: BackupReport) -> None:
    """Fill `backed_up` and `failures` from the client's reports, and log what they say."""
    outcomes = _merge_passes(report.project_passes)
    if not outcomes and report.ok:
        logger.warning("Account '%s': no projects found in any chat-capable org", account_slug)

    for outcome in outcomes:
        label = f"{account_slug}/{_project_folder(outcome.result)}"
        report.failures += [f"{label}: {item}" for item in outcome.not_saved]
        if outcome.result:
            report.backed_up.append(label)
            missing = len(outcome.not_saved)
            logger.info("Backed up %s%s", label, f", except {missing} item(s)" if missing else "")

    for folder, pulled in (
        (_CONVERSATIONS_DIR, report.standalone),
        (_MEMORY_DIR, report.memory),
    ):
        report.failures += [f"{account_slug}/{folder}: {item}" for item in pulled.not_saved]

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


def _load_manifest(directory: Path) -> dict[str, dict] | None:
    """claude-client's manifest for `directory` as {uuid: entry}, or None if unknown.

    None means "we have no idea what belongs here" — callers must not delete anything
    in that case. A missing/corrupt manifest is never read as "everything is stale".
    """
    path = directory / _MANIFEST_NAME
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Unreadable manifest %s, treating as unknown: %s", path, exc)
        return None
    entries = (
        {uuid: entry for uuid, entry in raw.items() if isinstance(entry, dict)}
        if isinstance(raw, dict)
        else None
    )
    if entries is None or any(
        not isinstance(entry.get("filename"), str) for entry in entries.values()
    ):
        logger.warning("Unexpected manifest shape in %s, treating as unknown", path)
        return None
    return entries


def _manifest_filenames(directory: Path) -> set[str] | None:
    """Filenames claude-client's manifest claims for `directory`, or None if unknown."""
    entries = _load_manifest(directory)
    if entries is None:
        return None
    return {entry["filename"] for entry in entries.values()}


def _attachment_keep_set(entries: dict[str, dict]) -> dict[str, set[str]] | None:
    """{conv_uuid: {image filename}} the manifest claims under `attachments/`, or None.

    None (fail closed: keep everything under attachments/) unless every entry has a
    well-formed `attachments` list whose paths are all `attachments/<that uuid>/<name>`.
    An entry without the field was written by a pre-attachments client, so its images
    (if any) are simply not known yet.
    """
    keep: dict[str, set[str]] = {}
    for uuid, entry in entries.items():
        paths = entry.get(_ATTACHMENTS_KEY)
        if not isinstance(paths, list) or uuid in {"", ".", ".."}:
            return None
        names = set()
        for relpath in paths:
            if not isinstance(relpath, str):
                return None
            parts = PurePosixPath(relpath).parts
            if len(parts) != 3 or parts[:2] != (_ATTACHMENTS_DIR, uuid):
                return None
            names.add(parts[2])
        keep[uuid] = names
    return keep


def _reconcile_conversations_dir(conversations_dir: Path) -> list[str]:
    """Sweep a conversations dir and its `attachments/` tree against its manifest.

    `attachments/` itself is never removed wholesale. Inside it, a uuid dir of a
    conversation absent from the manifest goes, and so does any file not listed for its
    conversation — but only when the manifest fully describes the attachments (see
    `_attachment_keep_set`); otherwise nothing under `attachments/` is touched.
    """
    entries = _load_manifest(conversations_dir)
    if entries is None:
        logger.warning("Reconcile: no manifest in %s — skipping", conversations_dir)
        return []
    filenames = {entry["filename"] for entry in entries.values()}
    removed = _sweep(conversations_dir, filenames | {_ATTACHMENTS_DIR})

    attachments_dir = conversations_dir / _ATTACHMENTS_DIR
    if not attachments_dir.is_dir():
        return removed
    keep = _attachment_keep_set(entries)
    if keep is None:
        logger.warning(
            "Reconcile: manifest in %s doesn't list attachments for every conversation "
            "(pre-attachments pull?) — leaving %s untouched",
            conversations_dir,
            attachments_dir,
        )
        return removed
    removed += _sweep(attachments_dir, set(keep))
    for uuid, names in sorted(keep.items()):
        conversation_attachments = attachments_dir / uuid
        if conversation_attachments.is_dir():
            removed += _sweep(conversation_attachments, names)
    return removed


def _sweep(directory: Path, keep: set[str]) -> list[str]:
    """Delete children of `directory` absent from `keep`/`_ALWAYS_KEEP`. Returns removed paths."""
    removed = []
    for child in sorted(directory.iterdir()):
        if child.name in _ALWAYS_KEEP or child.name in keep:
            continue
        logger.info("Reconcile: removing orphan %s", child)
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
        removed.append(str(child))
    return removed


def _reconcile_account(account_dir: Path, backup_root: Path) -> list[str]:
    """Delete anything under `account_dir` that no pull manifest claims.

    Requires a just-completed, fully successful pull for this account, so the manifests
    it wrote reflect the web as of now — callers must gate on that (see run_backup).
    Never touches `.git`, `project.md`, or manifest sidecars; skips (never deletes) any
    subtree with no manifest, since a missing manifest means the sweep has no reliable
    knowledge of what belongs there. Never looks inside a project's `files/`: the client
    prunes that folder itself, and may keep an old copy there on purpose.
    """
    account_dir = account_dir.resolve()
    backup_root = backup_root.resolve()
    if account_dir.parent != backup_root or not account_dir.is_dir():
        logger.error(
            "Reconcile: refusing to sweep %s — not a direct account dir under %s",
            account_dir,
            backup_root,
        )
        return []

    project_slugs = _manifest_filenames(account_dir)
    if project_slugs is None:
        logger.error(
            "Reconcile: no %s in %s — run a normal backup first to seed manifests.",
            _MANIFEST_NAME,
            account_dir,
        )
        return []

    existing_project_dirs = [
        p
        for p in account_dir.iterdir()
        if p.is_dir() and p.name != ".git" and p.name not in _RESERVED_ACCOUNT_DIRS
    ]
    if len(project_slugs) < len(existing_project_dirs) * (1 - _MAX_PRUNE_FRACTION):
        logger.error(
            "Reconcile: refusing to sweep %s — manifest names only %d of %d project dirs "
            "(more than %.0f%% would be removed); this looks like a partial pull, not "
            "genuine web-side deletions.",
            account_dir,
            len(project_slugs),
            len(existing_project_dirs),
            _MAX_PRUNE_FRACTION * 100,
        )
        return []

    removed = _sweep(account_dir, project_slugs | _RESERVED_ACCOUNT_DIRS)
    for slug in sorted(project_slugs):
        project_dir = account_dir / slug
        if not project_dir.is_dir():
            continue
        docs_dir = project_dir / "docs"
        if docs_dir.is_dir():
            names = _manifest_filenames(docs_dir)
            if names is None:
                logger.warning("Reconcile: no manifest in %s — skipping", docs_dir)
            else:
                removed += _sweep(docs_dir, names)
        if (project_dir / _CONVERSATIONS_DIR).is_dir():
            removed += _reconcile_conversations_dir(project_dir / _CONVERSATIONS_DIR)

    # Account-level standalone conversations: reserved from wholesale removal above, but
    # still swept internally against its own manifest — same treatment as a project's
    # conversations subdir, just one level up.
    standalone_dir = account_dir / _CONVERSATIONS_DIR
    if standalone_dir.is_dir():
        removed += _reconcile_conversations_dir(standalone_dir)

    logger.info("Reconcile: %d orphan(s) removed under %s", len(removed), account_dir)
    return removed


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


def _reconcile_after(report: BackupReport, account: Account, out_dir: Path) -> None:
    """Run the --reconcile sweep for an account, unless something in it was not saved."""
    if not report.ok:
        logger.error(
            "Reconcile: skipping account '%s' — it had failures this run, so its "
            "manifests may not reflect the web.",
            account.slug,
        )
        return
    try:
        report.reconciled = _reconcile_account(out_dir / account.slug, out_dir)
    except OSError as exc:
        logger.exception("Reconcile: account '%s' failed: %s", account.slug, exc)
        report.failures.append(f"{account.slug}: reconcile failed: {exc}")


def run_backup(
    out_dir: str | Path | None = None,
    *,
    prune: bool = False,
    reconcile: bool = False,
    commit: Commit = Commit.NEVER,
) -> int:
    """Back up every configured account. Returns a process exit code.

    Whatever fails ends here, in one notification: the pull, the snapshot, or what kept them
    from starting.
    """
    failures = _failures_of_run(out_dir, prune=prune, reconcile=reconcile, commit=commit)
    if not failures:
        return 0
    return _EXIT_FAILED_AND_NOTIFIED if _notify(_notification(failures)) else _EXIT_FAILED


def _failures_of_run(
    out_dir: str | Path | None, *, prune: bool, reconcile: bool, commit: Commit
) -> list[str]:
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
        return _pull_and_commit(accounts, out_dir, prune=prune, reconcile=reconcile, commit=commit)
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


def _pull_and_commit(
    accounts: list[Account], out_dir: Path, *, prune: bool, reconcile: bool, commit: Commit
) -> list[str]:
    """Pull every account, then make the snapshot. Returns one line per failure, logged."""
    if prune:
        logger.info("Prune enabled: items removed on the web will be deleted locally.")

    reports: list[BackupReport] = []
    for account in accounts:
        report = backup_account(account, out_dir, prune=prune)
        if reconcile:
            _reconcile_after(report, account, out_dir)
        reports.append(report)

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
        "across %d account(s)%s.",
        sum(len(report.backed_up) for report in reports),
        sum(report.standalone_conversations for report in reports),
        sum(report.memory_files for report in reports),
        len(accounts),
        f", {sum(len(report.reconciled) for report in reports)} orphan(s) reconciled"
        if reconcile
        else "",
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
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help=(
            "One-time sweep: delete anything on disk absent from the pull manifests. "
            "Requires a prior --prune (or plain) run to have written the manifests. "
            "Implies --prune. Run once, inspect the git diff, then stop using it. "
            "Never commits, even if it fails, so there is a diff to inspect."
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
            "Don't commit what was saved if the run fails, to inspect it first. Implied by "
            "--out and --reconcile."
        ),
    )
    return parser


def main() -> None:
    init_logging()
    parser = _build_parser()
    args = parser.parse_args()
    prune = args.prune or args.reconcile or _env_flag(_PRUNE_ENV)
    commit = Commit.ALWAYS if args.commit else Commit.IF_FAILED
    # --out is a one-off copy: it must not become a git repo, or be pushed to the mirror. What
    # --reconcile deletes is meant to be inspected first.
    if args.no_commit or args.out is not None or args.reconcile:
        if args.commit:
            parser.error("--commit can't be used with --out or --reconcile, which never commit")
        commit = Commit.NEVER
    raise SystemExit(run_backup(args.out, prune=prune, reconcile=args.reconcile, commit=commit))


if __name__ == "__main__":
    main()
