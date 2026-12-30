"""Unit tests for the backup pipeline.

claude-client is mocked at its public API (`ClaudeClient.projects.pull_all`), but what the
mocks return are its real report types, so a renamed field fails here. Multi-org fanout,
output layout, and per-project failure isolation are claude-client's own test coverage, not
duplicated here. `test_nightly.py` runs the real client over a fake claude.ai.
"""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from claude_client import (
    AccountPullResult,
    AuthError,
    FailureCause,
    ItemKind,
    NotSaved,
    ProjectPullResult,
    PullReport,
    Unrendered,
    UnrenderedPart,
)
from claude_client.render import slugify
from curl_cffi.requests.exceptions import DNSError, RequestException

from claude_web_backup.backup import (
    Account,
    BackupReport,
    Commit,
    _env_flag,
    _notify,
    _reconcile_account,
    backup_account,
    load_accounts,
    main,
    run_backup,
)

TOKEN = "sk-ant-sid01-test"
FAILED_AND_NOTIFIED = 80


def _write_manifest(directory, filenames: list[str]) -> None:
    """Write a minimal claude-client-style manifest naming these filenames."""
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        f"uuid-{i}": {"filename": name, "updated_at": ""} for i, name in enumerate(filenames)
    }
    (directory / ".claude-pull-manifest.json").write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------- slugify
# (slugify itself lives in and is tested by claude-client; this just sanity-checks
# the import claude-web-backup relies on still resolves.)


def test_slugify_importable_from_claude_client():
    assert slugify("My Cool Project!") == "my-cool-project"


# ------------------------------------------------------------------ load_accounts


def test_load_accounts_reads_prefixed_env_vars(monkeypatch):
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "tok-a")
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_WORK", "tok-b")
    monkeypatch.setenv("UNRELATED_VAR", "ignored")

    accounts = load_accounts()

    assert accounts == [
        Account(slug="personal", token="tok-a"),
        Account(slug="work", token="tok-b"),
    ]


def test_load_accounts_skips_empty_values(monkeypatch):
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_PERSONAL", "")
    monkeypatch.setenv("CLAUDE_BACKUP_TOKEN_WORK", "tok-b")

    accounts = load_accounts()

    assert accounts == [Account(slug="work", token="tok-b")]


def test_load_accounts_ignores_unrelated_env_vars(monkeypatch):
    monkeypatch.delenv("CLAUDE_BACKUP_TOKEN_PERSONAL", raising=False)
    monkeypatch.delenv("CLAUDE_BACKUP_TOKEN_WORK", raising=False)
    monkeypatch.setenv("UNRELATED_VAR", "ignored")

    assert load_accounts() == []


# --------------------------------------------------------------------- backup_account
#
# backup_account turns the client's reports into one BackupReport: every item in a
# `not_saved` list is one failure, and a failed project triggers one retry pass of the whole
# account pull before being reported as final. The pull itself is claude-client's job.


def _failed(
    kind: ItemKind, id: str, name: str, cause: FailureCause = FailureCause.HTTP, detail: str = "500"
) -> NotSaved:
    return NotSaved(kind, id, name, cause, detail)


def _project(
    name: str,
    *not_saved: NotSaved,
    uuid: str | None = None,
    folder: str | None = None,
    error: Exception | None = None,
    project_md_error: Exception | None = None,
    docs: dict[str, str] | None = None,
    unrendered: tuple[Unrendered, ...] = (),
) -> ProjectPullResult:
    """One project's result, filled the way pull_all does.

    `error` is a pull that stopped halfway; `project_md_error` one that got through and only
    missed its project.md.
    """
    uuid = uuid or f"uuid-{slugify(name)}"
    result = ProjectPullResult(
        ok=not (error or project_md_error),
        error=error or project_md_error,
        uuid=uuid,
        name=name,
        path=Path("/synthetic") / (folder or slugify(name)),
    )
    result.docs.update(docs or {})
    if project_md_error:
        item = NotSaved.from_error(ItemKind.PROJECT, uuid, "project.md", project_md_error)
        result.project.fail(item)
    if error:
        result.project.fail(NotSaved.from_error(ItemKind.PROJECT, uuid, name, error))
    sections = {ItemKind.DOC: result.docs, ItemKind.FILE: result.files}
    for item in not_saved:
        sections.get(item.kind, result.conversations).fail(item)
    result.conversations.unrendered.extend(unrendered)
    return result


def _pulled(*projects: ProjectPullResult, deleted: tuple[str, ...] = ()) -> AccountPullResult:
    result = AccountPullResult()
    for project in projects:
        result[project.name] = project
        result.projects.append(project)
    result.deleted.extend(deleted)
    return result


def _pull_report(statuses: dict[str, str] | None = None, *not_saved: NotSaved) -> PullReport:
    report = PullReport()
    report.update(statuses or {})
    for item in not_saved:
        report.fail(item)
    return report


def _mock_client(
    *passes: AccountPullResult | Exception,
    standalone: PullReport | None = None,
    memory: PullReport | None = None,
) -> MagicMock:
    """`passes` is what each pull_all call does, in order; one more call than that fails."""
    client = MagicMock()
    client.projects.pull_all.side_effect = passes or [_pulled()]
    client.conversations.pull_standalone.return_value = standalone or PullReport()
    client.memory.pull.return_value = memory or PullReport()
    return client


@pytest.fixture
def back_up(tmp_path):
    """Runs backup_account over a mocked client, without waiting between attempts."""

    def run(client: MagicMock, *, prune: bool = False) -> BackupReport:
        with (
            patch("claude_web_backup.backup.ClaudeClient", return_value=client),
            patch("claude_web_backup.backup.time.sleep"),
        ):
            return backup_account(Account(slug="personal", token=TOKEN), tmp_path, prune=prune)

    return run


BOOM = RequestException("boom")
CHAT = _failed(ItemKind.CONVERSATION, "chat-1", "plans-chat-1.md")
CHAT_FAILURE = "personal/a: conversation plans-chat-1.md [chat-1]: http (500)"
DOC = _failed(ItemKind.DOC, "doc-1", "notes.md")
DOC_FAILURE = "personal/a: doc notes.md [doc-1]: http (500)"


def test_backup_account_maps_successful_projects_to_report(back_up, tmp_path):
    client = _mock_client(_pulled(_project("Project A"), _project("Project B")))

    report = back_up(client)

    assert report.ok
    assert report.backed_up == ["personal/project-a", "personal/project-b"]
    assert report.failures == []
    client.projects.pull_all.assert_called_once_with(tmp_path / "personal", prune=False)


def test_an_item_not_saved_is_one_failure_and_does_not_retry_the_account(back_up):
    client = _mock_client(_pulled(_project("A", CHAT), _project("B")))

    report = back_up(client)

    assert not report.ok
    assert report.failures == [CHAT_FAILURE]
    assert report.backed_up == ["personal/a", "personal/b"]
    assert client.projects.pull_all.call_count == 1


def test_a_project_still_failing_after_the_retry_is_reported_once(back_up):
    client = _mock_client(
        _pulled(_project("A", error=BOOM), _project("B")),
        _pulled(_project("A", error=BOOM), _project("B")),
    )

    report = back_up(client)

    assert report.failures == ["personal/a: project A [uuid-a]: network (RequestException)"]
    assert report.backed_up == ["personal/b"]
    assert client.projects.pull_all.call_count == 2


def test_a_project_that_recovers_on_the_retry_is_not_a_failure(back_up):
    client = _mock_client(
        _pulled(_project("A", error=BOOM), _project("B", CHAT)),
        _pulled(_project("A"), _project("B")),
    )

    report = back_up(client)

    assert report.ok
    assert report.backed_up == ["personal/a", "personal/b"]


def test_a_project_that_fails_only_on_the_retry_is_a_failure(back_up):
    client = _mock_client(
        _pulled(_project("A", error=BOOM), _project("B")),
        _pulled(_project("A"), _project("B", error=BOOM)),
    )

    report = back_up(client)

    assert report.failures == ["personal/b: project B [uuid-b]: network (RequestException)"]
    assert report.backed_up == ["personal/a"]


def test_an_item_that_fails_only_on_the_retry_is_a_failure(back_up):
    client = _mock_client(
        _pulled(_project("A"), _project("B", error=BOOM)),
        _pulled(_project("A", CHAT), _project("B")),
    )

    assert back_up(client).failures == [CHAT_FAILURE]


def test_a_failed_project_is_not_hidden_by_a_namesake(back_up):
    """In the result's dict only the last one of the two shows."""
    broken = _project("Same", uuid="u1", folder="same-u1", error=BOOM)
    fine = _project("Same", uuid="u2", folder="same-u2")
    client = _mock_client(_pulled(broken, fine), _pulled(broken, fine))

    report = back_up(client)

    assert client.projects.pull_all.call_count == 2
    assert report.failures == ["personal/same-u1: project Same [u1]: network (RequestException)"]
    assert report.backed_up == ["personal/same-u2"]


def test_a_project_missing_from_the_retry_keeps_its_failure(back_up):
    client = _mock_client(
        _pulled(_project("A", CHAT), _project("B", error=BOOM)), _pulled(_project("B"))
    )

    assert back_up(client).failures == [CHAT_FAILURE]


def test_a_retry_that_stops_halfway_keeps_what_the_first_pass_could_not_save(back_up):
    """It never reached the chat, so its silence about it isn't good news."""
    client = _mock_client(
        _pulled(_project("A", CHAT, project_md_error=BOOM)),
        _pulled(_project("A", error=BOOM)),
    )

    assert sorted(back_up(client).failures) == [
        CHAT_FAILURE,
        "personal/a: project A [uuid-a]: network (RequestException)",
        "personal/a: project project.md [uuid-a]: network (RequestException)",
    ]


def test_a_retry_that_stops_halfway_clears_what_it_did_save(back_up):
    client = _mock_client(
        _pulled(_project("A", DOC, error=BOOM)),
        _pulled(_project("A", error=BOOM, docs={"notes.md": "created"})),
    )

    assert back_up(client).failures == [
        "personal/a: project A [uuid-a]: network (RequestException)"
    ]


def test_an_item_failing_in_both_passes_for_different_reasons_is_one_failure(back_up):
    timeout = _failed(ItemKind.DOC, "doc-1", "notes.md", FailureCause.NETWORK, "Timeout")
    client = _mock_client(
        _pulled(_project("A", timeout, error=BOOM)), _pulled(_project("A", DOC, error=BOOM))
    )

    failures = back_up(client).failures

    assert len(failures) == 2
    assert DOC_FAILURE in failures


def test_a_retry_that_only_missed_project_md_replaces_the_first_pass(back_up):
    client = _mock_client(
        _pulled(_project("A", CHAT, error=BOOM)), _pulled(_project("A", project_md_error=BOOM))
    )

    assert back_up(client).failures == [
        "personal/a: project project.md [uuid-a]: network (RequestException)"
    ]


def test_a_retry_that_raises_reports_the_first_pass_too(back_up):
    client = _mock_client(
        _pulled(_project("A", CHAT), _project("B", error=BOOM)), AuthError("token expired")
    )

    report = back_up(client)

    assert report.failures == [
        "personal: token expired",
        CHAT_FAILURE,
        "personal/b: project B [uuid-b]: network (RequestException)",
    ]
    client.conversations.pull_standalone.assert_not_called()


def test_the_retry_pass_waits_for_the_network_like_the_first(back_up):
    client = _mock_client(
        _pulled(_project("A", error=BOOM)), DNSError("no such host"), _pulled(_project("A"))
    )

    report = back_up(client)

    assert report.ok
    assert client.projects.pull_all.call_count == 3
    client.conversations.pull_standalone.assert_called_once()


def test_the_retry_log_says_the_reason_and_never_the_message(back_up, caplog):
    secret = RequestException("https://claude.ai/marker")
    client = _mock_client(_pulled(_project("A", error=secret)), _pulled(_project("A")))

    back_up(client)

    assert "a (network (RequestException))" in caplog.text
    assert "marker" not in caplog.text


def test_unrendered_and_deleted_of_both_passes_are_kept_without_repeats(back_up):
    """Only the pass that renders a chat or deletes a folder lists it; a project file is
    listed by both."""
    chat = Unrendered("chat-1", "plans-chat-1.md", UnrenderedPart.BLOCK, "widget", 1)
    sheet = Unrendered("file-1", "numbers.xlsx", UnrenderedPart.PROJECT_FILE, "blob", 1)
    client = _mock_client(
        _pulled(
            _project("A", unrendered=(chat, sheet)), _project("B", error=BOOM), deleted=("gone",)
        ),
        _pulled(_project("A", unrendered=(sheet,)), _project("B")),
    )

    report = back_up(client, prune=True)

    assert report.ok
    assert report.unrendered == [chat, sheet]
    assert report.pruned == ["gone"]


def test_backup_account_records_auth_error_as_account_failure(back_up):
    report = back_up(_mock_client(AuthError("Session token is invalid or expired.")))

    assert report.failures == ["personal: Session token is invalid or expired."]
    assert report.backed_up == []


def test_an_unexpected_error_fails_the_account_and_skips_the_rest(back_up):
    client = _mock_client(OSError("disk full"))

    report = back_up(client)

    assert report.failures == ["personal: disk full"]
    assert report.backed_up == []
    client.conversations.pull_standalone.assert_not_called()


def test_backup_account_retries_transient_network_error_then_succeeds(back_up):
    dns = DNSError("Could not resolve host: claude.ai")
    client = _mock_client(dns, dns, _pulled(_project("A")))

    report = back_up(client)

    assert report.ok
    assert report.backed_up == ["personal/a"]
    assert client.projects.pull_all.call_count == 3


def test_backup_account_gives_up_after_max_retries(back_up):
    client = _mock_client(*[DNSError("Could not resolve host: claude.ai")] * 5)

    report = back_up(client)

    assert not report.ok
    assert client.projects.pull_all.call_count == 4


def test_backup_account_empty_results_is_ok(back_up):
    report = back_up(_mock_client())

    assert report.ok
    assert report.backed_up == []


# ------------------------------------------- backup_account: standalone conversations, memory


def test_backup_account_pulls_standalone_conversations_and_memory(back_up, tmp_path):
    client = _mock_client(_pulled(_project("A")))

    back_up(client, prune=True)

    account_dir = tmp_path / "personal"
    client.conversations.pull_standalone.assert_called_once_with(
        account_dir / "conversations", prune=True
    )
    client.memory.pull.assert_called_once_with(account_dir / "memory", prune=True)


def test_only_saved_items_count_in_the_totals(back_up):
    statuses = {"a": "created", "b": "updated", "c": "unchanged", "d": "deleted"}
    client = _mock_client(
        standalone=_pull_report({**statuses, "attachments/chat-1/shot.webp": "created"}, CHAT),
        memory=_pull_report(statuses, _failed(ItemKind.MEMORY, "org-1/x.md", "org-1/x.md")),
    )

    report = back_up(client)

    assert report.standalone_conversations == 3
    assert report.memory_files == 3


def test_failed_standalone_items_and_memory_files_are_one_failure_each(back_up):
    picture = _failed(ItemKind.IMAGE, "img-1", "attachments/chat-1/img-1-shot")
    unsafe = NotSaved(ItemKind.MEMORY, "org-1/../x.md", "org-1/../x.md", FailureCause.UNSAFE_PATH)
    client = _mock_client(
        standalone=_pull_report({"plans-chat-1.md": "created"}, picture),
        memory=_pull_report({}, unsafe),
    )

    assert back_up(client).failures == [
        "personal/conversations: image attachments/chat-1/img-1-shot [img-1]: http (500)",
        "personal/memory: memory org-1/../x.md: unsafe path",
    ]


def test_an_error_in_a_later_call_does_not_hide_earlier_failures(back_up):
    client = _mock_client(_pulled(_project("A", CHAT)), standalone=_pull_report({}, CHAT))
    client.memory.pull.side_effect = OSError("disk full")

    assert back_up(client).failures == [
        "personal: disk full",
        CHAT_FAILURE,
        "personal/conversations: conversation plans-chat-1.md [chat-1]: http (500)",
    ]


def test_reconcile_never_removes_the_memory_dir(tmp_path):
    """memory/ is not a project, so it's absent from the project manifest, but the sweep
    must leave it (and everything claude-client mirrored into it) alone."""
    account_dir = tmp_path / "personal"
    (account_dir / "project-a").mkdir(parents=True)
    (account_dir / ".claude-pull-manifest.json").write_text(
        json.dumps({"uuid-a": {"filename": "project-a", "updated_at": "x"}})
    )
    memory_file = account_dir / "memory" / "org-1" / "profile.md"
    memory_file.parent.mkdir(parents=True)
    memory_file.write_text("---\nname: Profile\n---\n")

    removed = _reconcile_account(account_dir, tmp_path)

    assert removed == []
    assert memory_file.read_text() == "---\nname: Profile\n---\n"


# ---------------------------------------------------------------------- run_backup
#
# The process-level contract: exit non-zero if any account or project failed —
# a silent backup is worse than none.


@patch("claude_web_backup.backup.load_accounts")
def test_run_backup_no_accounts_is_an_error(mock_accounts):
    mock_accounts.return_value = []

    assert run_backup() == FAILED_AND_NOTIFIED


@patch("claude_web_backup.backup._notify")
@patch("claude_web_backup.backup.load_accounts")
@patch("claude_web_backup.backup.backup_account")
def test_run_backup_returns_zero_when_all_succeed(
    mock_backup_account, mock_accounts, mock_notify, tmp_path
):
    mock_accounts.return_value = [Account(slug="personal", token=TOKEN)]
    mock_backup_account.return_value = BackupReport(backed_up=["personal/A"])

    assert run_backup(tmp_path) == 0
    mock_notify.assert_not_called()


@patch("claude_web_backup.backup._notify")
@patch("claude_web_backup.backup.load_accounts")
@patch("claude_web_backup.backup.backup_account")
def test_run_backup_fails_and_notifies_when_any_failure(
    mock_backup_account, mock_accounts, mock_notify, tmp_path
):
    mock_accounts.return_value = [Account(slug="personal", token=TOKEN)]
    mock_backup_account.return_value = BackupReport(
        backed_up=["personal/A"], failures=["personal/B"]
    )

    assert run_backup(tmp_path) == FAILED_AND_NOTIFIED
    mock_notify.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("notify-send"),
        subprocess.TimeoutExpired(["notify-send"], timeout=5),
        ValueError("embedded null byte"),
    ],
)
@patch("claude_web_backup.backup.subprocess.run")
def test_notify_is_best_effort(mock_run, error):
    mock_run.side_effect = error

    assert _notify("backup failed") is False  # and it doesn't raise


@pytest.mark.parametrize(("count", "lines"), [(10, 11), (11, 12), (5000, 12)])
@patch("claude_web_backup.backup._notify")
@patch("claude_web_backup.backup.load_accounts")
@patch("claude_web_backup.backup.backup_account")
def test_a_long_list_of_failures_is_cut_in_the_notification_but_not_in_the_log(
    mock_backup_account, mock_accounts, mock_notify, tmp_path, caplog, count, lines
):
    mock_accounts.return_value = [Account(slug="personal", token=TOKEN)]
    mock_backup_account.return_value = BackupReport(failures=[f"item {i}." for i in range(count)])

    run_backup(tmp_path)

    message = mock_notify.call_args.args[0]
    assert message.startswith(f"{count} failure(s):\nitem 0.\n")
    assert len(message.splitlines()) == lines
    assert ("more, see the log" in message) is (count > 10)
    assert f"item {count - 1}." in caplog.text


@pytest.mark.parametrize(
    ("args", "commit"),
    [
        ([], Commit.IF_FAILED),
        (["--commit"], Commit.ALWAYS),
        (["--no-commit"], Commit.NEVER),
        (["--out", "elsewhere"], Commit.NEVER),
        (["--reconcile"], Commit.NEVER),
    ],
)
@patch("claude_web_backup.backup.init_logging")
@patch("claude_web_backup.backup.run_backup", return_value=1)
def test_when_a_run_commits_what_it_saved(
    mock_run_backup, _mock_logging, monkeypatch, args, commit
):
    """--out is a one-off copy, which must not become a git repo."""
    monkeypatch.setattr(sys, "argv", ["claude-backup", *args])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    assert mock_run_backup.call_args.kwargs["commit"] is commit


@pytest.mark.parametrize("other", [["--no-commit"], ["--out", "elsewhere"], ["--reconcile"]])
@patch("claude_web_backup.backup.init_logging")
@patch("claude_web_backup.backup.run_backup")
def test_commit_is_refused_with_an_option_that_never_commits(
    mock_run_backup, _mock_logging, monkeypatch, other
):
    monkeypatch.setattr(sys, "argv", ["claude-backup", "--commit", *other])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    mock_run_backup.assert_not_called()


# ------------------------------------------------------------------------- prune


@patch("claude_web_backup.backup.ClaudeClient")
def test_backup_account_threads_prune_to_pull_all(mock_client_cls, tmp_path):
    mock_client_cls.return_value = _mock_client(_pulled(_project("Project A")))

    backup_account(Account(slug="personal", token=TOKEN), tmp_path, prune=True)

    mock_client_cls.return_value.projects.pull_all.assert_called_once_with(
        tmp_path / "personal", prune=True
    )


@patch("claude_web_backup.backup.load_accounts")
@patch("claude_web_backup.backup.backup_account")
def test_run_backup_threads_prune_to_backup_account(mock_backup_account, mock_accounts, tmp_path):
    mock_accounts.return_value = [Account(slug="personal", token=TOKEN)]
    mock_backup_account.return_value = BackupReport(backed_up=["personal/A"])

    run_backup(tmp_path, prune=True)

    mock_backup_account.assert_called_once_with(
        Account(slug="personal", token=TOKEN), tmp_path, prune=True
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("True", True),
        ("yes", True),
        ("on", True),
        ("", False),
        ("0", False),
        ("false", False),
        ("garbage", False),
    ],
)
def test_env_flag_parses_truthy_values(monkeypatch, value, expected):
    monkeypatch.setenv("CLAUDE_BACKUP_PRUNE", value)
    assert _env_flag("CLAUDE_BACKUP_PRUNE") is expected


def test_env_flag_defaults_false_when_unset(monkeypatch):
    monkeypatch.delenv("CLAUDE_BACKUP_PRUNE", raising=False)
    assert _env_flag("CLAUDE_BACKUP_PRUNE") is False


@patch("claude_web_backup.backup._reconcile_account")
@patch("claude_web_backup.backup.load_accounts")
@patch("claude_web_backup.backup.backup_account")
def test_run_backup_skips_reconcile_when_account_has_failures(
    mock_backup_account, mock_accounts, mock_reconcile, tmp_path
):
    mock_accounts.return_value = [Account(slug="personal", token=TOKEN)]
    mock_backup_account.return_value = BackupReport(failures=["personal: boom"])

    assert run_backup(tmp_path, reconcile=True) == FAILED_AND_NOTIFIED
    mock_reconcile.assert_not_called()


@patch("claude_web_backup.backup._reconcile_account")
@patch("claude_web_backup.backup.load_accounts")
@patch("claude_web_backup.backup.backup_account")
def test_run_backup_reconciles_when_account_succeeds(
    mock_backup_account, mock_accounts, mock_reconcile, tmp_path
):
    mock_accounts.return_value = [Account(slug="personal", token=TOKEN)]
    mock_backup_account.return_value = BackupReport(backed_up=["personal/A"])
    mock_reconcile.return_value = ["personal/stale.md"]

    assert run_backup(tmp_path, reconcile=True) == 0
    mock_reconcile.assert_called_once_with(tmp_path / "personal", tmp_path)


# ------------------------------------------------------------------- _reconcile_account
#
# Pure filesystem logic — no SDK mocking needed. Manifests are hand-written in the
# same shape claude-client's own _manifest.save() produces.


def test_reconcile_removes_orphan_project_directory(tmp_path):
    account_dir = tmp_path / "personal"
    kept = [f"kept-project-{i}" for i in range(9)]
    _write_manifest(account_dir, kept)
    for name in kept:
        (account_dir / name).mkdir(parents=True)
    (account_dir / "orphan-project").mkdir(parents=True)  # 1 of 10 dirs, under the 20% tripwire

    removed = _reconcile_account(account_dir, tmp_path)

    assert not (account_dir / "orphan-project").exists()
    for name in kept:
        assert (account_dir / name).exists()
    assert str(account_dir / "orphan-project") in removed


def test_reconcile_removes_orphan_doc_and_conversation(tmp_path):
    account_dir = tmp_path / "personal"
    project_dir = account_dir / "my-project"
    _write_manifest(account_dir, ["my-project"])
    _write_manifest(project_dir / "docs", ["keep.md"])
    _write_manifest(project_dir / "conversations", ["keep-abcd1234.md"])
    (project_dir / "docs" / "keep.md").write_text("kept")
    (project_dir / "docs" / "stale.md").write_text("stale")
    (project_dir / "conversations" / "keep-abcd1234.md").write_text("kept")
    (project_dir / "conversations" / "stale-deadbeef.md").write_text("stale")
    (project_dir / "project.md").write_text("metadata")

    removed = _reconcile_account(account_dir, tmp_path)

    assert not (project_dir / "docs" / "stale.md").exists()
    assert not (project_dir / "conversations" / "stale-deadbeef.md").exists()
    assert (project_dir / "docs" / "keep.md").exists()
    assert (project_dir / "conversations" / "keep-abcd1234.md").exists()
    assert (project_dir / "project.md").exists()  # never tracked in any manifest, always kept
    assert len(removed) == 2


def test_reconcile_keeps_manifest_sidecars(tmp_path):
    account_dir = tmp_path / "personal"
    _write_manifest(account_dir, ["my-project"])
    (account_dir / "my-project").mkdir(parents=True)
    (account_dir / ".claude-pull-manifest.json.tmp").write_text("{}")
    (account_dir / ".claude-pull-manifest.json.corrupt").write_text("not json")

    removed = _reconcile_account(account_dir, tmp_path)

    assert removed == []
    assert (account_dir / ".claude-pull-manifest.json.tmp").exists()
    assert (account_dir / ".claude-pull-manifest.json.corrupt").exists()


def test_reconcile_refuses_when_manifest_missing(tmp_path):
    account_dir = tmp_path / "personal"
    account_dir.mkdir(parents=True)
    (account_dir / "some-project").mkdir()

    removed = _reconcile_account(account_dir, tmp_path)

    assert removed == []
    assert (account_dir / "some-project").exists()


def test_reconcile_refuses_dir_outside_backup_root(tmp_path):
    outside = tmp_path.parent / "not-under-backup-root"
    outside.mkdir(exist_ok=True)
    _write_manifest(outside, [])

    removed = _reconcile_account(outside, tmp_path)

    assert removed == []


def test_reconcile_never_touches_git(tmp_path):
    account_dir = tmp_path / "personal"
    _write_manifest(account_dir, ["my-project"])
    (account_dir / "my-project").mkdir(parents=True)
    git_dir = account_dir / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main")

    _reconcile_account(account_dir, tmp_path)

    assert (git_dir / "HEAD").exists()


def test_reconcile_tripwire_refuses_when_most_projects_would_be_removed(tmp_path):
    account_dir = tmp_path / "personal"
    # Manifest names only 1 of 5 existing project dirs — looks like a partial/incorrect
    # pull, not genuine web-side deletions. Must refuse rather than rmtree 4 of 5.
    _write_manifest(account_dir, ["kept-project"])
    for name in ["kept-project", "p2", "p3", "p4", "p5"]:
        (account_dir / name).mkdir(parents=True)

    removed = _reconcile_account(account_dir, tmp_path)

    assert removed == []
    for name in ["kept-project", "p2", "p3", "p4", "p5"]:
        assert (account_dir / name).exists()


def test_reconcile_keeps_conversations_dir_but_sweeps_stale_files_inside_it(tmp_path):
    """The account-level conversations/ directory is never itself a project, so it's
    absent from the project-slug manifest — must not be rmtree'd wholesale, but its own
    orphan files must still be cleaned up against its own manifest, same as any other
    docs/conversations subdir."""
    account_dir = tmp_path / "personal"
    _write_manifest(account_dir, ["my-project"])
    (account_dir / "my-project").mkdir(parents=True)

    standalone_dir = account_dir / "conversations"
    _write_manifest(standalone_dir, ["keep-chat-abcd1234.md"])
    (standalone_dir / "keep-chat-abcd1234.md").write_text("kept")
    (standalone_dir / "stale-chat-deadbeef.md").write_text("stale")

    removed = _reconcile_account(account_dir, tmp_path)

    assert standalone_dir.exists()  # never removed wholesale
    assert (standalone_dir / "keep-chat-abcd1234.md").exists()
    assert not (standalone_dir / "stale-chat-deadbeef.md").exists()
    assert str(standalone_dir / "stale-chat-deadbeef.md") in removed


def test_reconcile_tripwire_excludes_conversations_dir_from_project_count(tmp_path):
    """The conversations/ dir must not inflate the tripwire's denominator — a project
    manifest naming every real project dir should never be refused just because
    conversations/ (not a project) is also present on disk."""
    account_dir = tmp_path / "personal"
    _write_manifest(account_dir, ["kept-project"])
    (account_dir / "kept-project").mkdir(parents=True)
    _write_manifest(account_dir / "conversations", [])

    removed = _reconcile_account(account_dir, tmp_path)

    assert (account_dir / "kept-project").exists()
    assert (account_dir / "conversations").exists()
    assert removed == []


# --------------------------------------------------------- attachments (conversation images)
#
# claude-client saves images under conversations/attachments/<conv_uuid>/ and lists each
# conversation's saved paths in its manifest entry's `attachments` field.


def _write_conversations_manifest(directory, entries: dict[str, dict]) -> None:
    """Write a conversations manifest verbatim: {uuid: {filename, updated_at, attachments?}}."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".claude-pull-manifest.json").write_text(json.dumps(entries), encoding="utf-8")


def _write_image(conversations_dir, conv_uuid: str, name: str):
    path = conversations_dir / "attachments" / conv_uuid / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"webp")
    return path


@pytest.fixture
def project_conversations(tmp_path):
    """An account with one project whose conversations dir has one kept conversation."""
    account_dir = tmp_path / "personal"
    _write_manifest(account_dir, ["my-project"])
    conversations_dir = account_dir / "my-project" / "conversations"
    conversations_dir.mkdir(parents=True)
    (conversations_dir / "chat-aaaa1111.md").write_text("kept")
    return account_dir, conversations_dir


def test_reconcile_keeps_listed_attachments(tmp_path, project_conversations):
    account_dir, conversations_dir = project_conversations
    kept = _write_image(conversations_dir, "conv-a", "file-1-shot.webp")
    _write_conversations_manifest(
        conversations_dir,
        {
            "conv-a": {
                "filename": "chat-aaaa1111.md",
                "updated_at": "2026-11-08T00:00:00Z",
                "attachments": ["attachments/conv-a/file-1-shot.webp"],
            }
        },
    )

    removed = _reconcile_account(account_dir, tmp_path)

    assert removed == []
    assert kept.exists()
    assert (conversations_dir / "chat-aaaa1111.md").exists()


def test_reconcile_removes_unlisted_attachment_and_vanished_conversation_dir(
    tmp_path, project_conversations
):
    account_dir, conversations_dir = project_conversations
    kept = _write_image(conversations_dir, "conv-a", "file-1-shot.webp")
    unlisted = _write_image(conversations_dir, "conv-a", "file-2-stale.webp")
    vanished = _write_image(conversations_dir, "conv-gone", "file-3-old.webp")
    _write_conversations_manifest(
        conversations_dir,
        {
            "conv-a": {
                "filename": "chat-aaaa1111.md",
                "updated_at": "2026-11-08T00:00:00Z",
                "attachments": ["attachments/conv-a/file-1-shot.webp"],
            }
        },
    )

    removed = _reconcile_account(account_dir, tmp_path)

    assert kept.exists()
    assert not unlisted.exists()
    assert not vanished.parent.exists()
    assert sorted(removed) == sorted([str(unlisted), str(vanished.parent)])


def test_reconcile_leaves_attachments_untouched_for_pre_attachments_manifest(
    tmp_path, project_conversations
):
    """An entry without an `attachments` field (written by an older claude-client) means
    the manifest doesn't know which images belong — fail closed, delete nothing under
    attachments/, while the .md sweep itself still runs."""
    account_dir, conversations_dir = project_conversations
    image = _write_image(conversations_dir, "conv-a", "file-1-shot.webp")
    other = _write_image(conversations_dir, "conv-gone", "file-3-old.webp")
    (conversations_dir / "stale-deadbeef.md").write_text("stale")
    _write_manifest(conversations_dir, ["chat-aaaa1111.md"])  # no `attachments` fields

    removed = _reconcile_account(account_dir, tmp_path)

    assert image.exists()
    assert other.exists()
    assert removed == [str(conversations_dir / "stale-deadbeef.md")]


def test_reconcile_leaves_attachments_untouched_when_one_entry_lacks_the_field(
    tmp_path, project_conversations
):
    account_dir, conversations_dir = project_conversations
    vanished = _write_image(conversations_dir, "conv-gone", "file-3-old.webp")
    _write_conversations_manifest(
        conversations_dir,
        {
            "conv-a": {"filename": "chat-aaaa1111.md", "updated_at": "", "attachments": []},
            "conv-b": {"filename": "chat-bbbb2222.md", "updated_at": ""},
        },
    )

    _reconcile_account(account_dir, tmp_path)

    assert vanished.exists()


def test_reconcile_leaves_attachments_untouched_when_manifest_missing(
    tmp_path, project_conversations
):
    account_dir, conversations_dir = project_conversations
    image = _write_image(conversations_dir, "conv-a", "file-1-shot.webp")

    removed = _reconcile_account(account_dir, tmp_path)

    assert removed == []
    assert image.exists()


def test_reconcile_sweeps_standalone_attachments(tmp_path):
    account_dir = tmp_path / "personal"
    _write_manifest(account_dir, [])
    standalone_dir = account_dir / "conversations"
    (standalone_dir).mkdir(parents=True)
    (standalone_dir / "chat-aaaa1111.md").write_text("kept")
    kept = _write_image(standalone_dir, "conv-a", "file-1-shot.webp")
    vanished = _write_image(standalone_dir, "conv-gone", "file-3-old.webp")
    _write_conversations_manifest(
        standalone_dir,
        {
            "conv-a": {
                "filename": "chat-aaaa1111.md",
                "updated_at": "2026-11-08T00:00:00Z",
                "attachments": ["attachments/conv-a/file-1-shot.webp"],
            }
        },
    )

    removed = _reconcile_account(account_dir, tmp_path)

    assert kept.exists()
    assert removed == [str(vanished.parent)]
