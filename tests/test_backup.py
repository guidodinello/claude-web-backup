"""Unit tests for the backup pipeline.

claude-client is mocked at its public API (`ClaudeClient.projects.pull_all`), but what the
mocks return are its real report types, so a renamed field fails here. Multi-org fanout,
output layout, and per-project failure isolation are claude-client's own test coverage, not
duplicated here. `test_nightly.py` runs the real client over a fake claude.ai.
"""

import errno
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from claude_client import (
    AccountPullResult,
    AuthError,
    CloudflareChallengeError,
    FailureCause,
    ForbiddenError,
    ItemKind,
    NotSaved,
    ProjectPullResult,
    ProjectSyncResult,
    PullReport,
    Unrendered,
    UnrenderedPart,
)
from claude_client._outcome import stops_run
from claude_client.render import slugify
from curl_cffi.requests.exceptions import DNSError, HTTPError, RequestException, Timeout

from claude_web_backup.backup import (
    Account,
    BackupReport,
    Commit,
    _env_flag,
    _notify,
    backup_account,
    load_accounts,
    main,
    run_backup,
)

from .fake_claude import status

TOKEN = "sk-ant-sid01-test"
FAILED_AND_NOTIFIED = 80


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
# `not_saved` list is one failure (an organization only once, however many pulls list it), and a
# failed project is pulled once more, on its own, before being reported as final. The pull
# itself is claude-client's job.


def _failed(
    kind: ItemKind, id: str, name: str, cause: FailureCause = FailureCause.HTTP, detail: str = "500"
) -> NotSaved:
    return NotSaved(kind, id, name, cause, detail)


def _project(
    name: str,
    *not_saved: NotSaved,
    uuid: str | None = None,
    org_id: str = "org-1",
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
        org_id=org_id,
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


def _stayed(folder: str) -> ProjectPullResult:
    """A deleted project whose folder a prune couldn't remove, as pull_all lists it: `ok`, with
    the folder's name for its own and no organization."""
    result = ProjectPullResult(
        ok=True,
        uuid=f"uuid-{folder}",
        name=folder,
        path=Path("/synthetic") / folder,
        deleted_on_web=True,
    )
    result.project.fail(
        _failed(
            ItemKind.PROJECT,
            result.uuid,
            folder,
            FailureCause.LOCAL_FILE,
            "EACCES, folder not removed",
        )
    )
    return result


def _repulled(name: str, *not_saved: NotSaved, **kwargs) -> ProjectSyncResult:
    """The same project, as `pull` returns it on its own."""
    result = _project(name, *not_saved, **kwargs)
    return ProjectSyncResult(
        result.path, result.docs, result.conversations, result.files, result.project
    )


def _pulled(
    *projects: ProjectPullResult,
    deleted: tuple[str, ...] = (),
    orgs: tuple[NotSaved, ...] = (),
) -> AccountPullResult:
    result = AccountPullResult()
    for item in orgs:
        result.orgs.fail(item)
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
    retries: tuple[ProjectSyncResult | Exception, ...] = (),
    standalone: PullReport | None = None,
    memory: PullReport | None = None,
) -> MagicMock:
    """`passes` is what each pull_all call does, in order, and `retries` each pull of one
    project; one more call than that fails."""
    client = MagicMock()
    client.projects.pull_all.side_effect = passes or [_pulled()]
    client.scoped.return_value.projects.pull.side_effect = retries
    client.conversations.pull_standalone.return_value = standalone or PullReport()
    client.memory.pull.return_value = memory or PullReport()
    return client


def _retries(client: MagicMock) -> MagicMock:
    return client.scoped.return_value.projects.pull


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
A_FAILED = "personal/a: project A [uuid-a]: network (RequestException)"
B_FAILED = "personal/b: project B [uuid-b]: network (RequestException)"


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


def test_a_deleted_project_whose_folder_stayed_is_a_failure_and_not_backed_up(back_up):
    client = _mock_client(_pulled(_project("A"), _stayed("gone")))

    report = back_up(client, prune=True)

    assert report.failures == [
        "personal/gone: project gone [uuid-gone]: local file (EACCES, folder not removed)"
    ]
    assert report.backed_up == ["personal/a"]
    client.scoped.assert_not_called()  # there's nothing to pull again


def test_a_project_still_failing_after_the_retry_is_reported_once(back_up):
    client = _mock_client(_pulled(_project("A", error=BOOM), _project("B")), retries=(BOOM,) * 4)

    report = back_up(client)

    assert report.failures == [A_FAILED]
    assert report.backed_up == ["personal/b"]
    assert _retries(client).call_count == 4


def test_only_the_failed_projects_are_pulled_again_each_with_its_organization(back_up):
    client = _mock_client(
        _pulled(
            _project("A", CHAT, error=BOOM),
            _project("B"),
            _project("C", org_id="org-2", error=BOOM),
        ),
        retries=(_repulled("A"), _repulled("C")),
    )

    report = back_up(client, prune=True)

    assert report.ok
    assert report.backed_up == ["personal/a", "personal/b", "personal/c"]
    client.projects.pull_all.assert_called_once()
    assert client.scoped.call_args_list == [call("org-1"), call("org-2")]
    assert _retries(client).call_args_list == [
        call("uuid-a", Path("/synthetic/a"), prune=True),
        call("uuid-c", Path("/synthetic/c"), prune=True),
    ]


def test_an_item_that_fails_on_the_retry_is_a_failure(back_up):
    client = _mock_client(_pulled(_project("A", error=BOOM)), retries=(_repulled("A", CHAT),))

    report = back_up(client)

    assert report.failures == [CHAT_FAILURE]
    assert report.backed_up == ["personal/a"]


def test_a_retry_that_misses_project_md_again_is_a_failure(back_up):
    client = _mock_client(
        _pulled(_project("A", project_md_error=BOOM)),
        retries=(_repulled("A", project_md_error=BOOM),),
    )

    report = back_up(client)

    assert report.failures == [
        "personal/a: project project.md [uuid-a]: network (RequestException)"
    ]
    assert report.backed_up == []


def test_a_failed_project_is_not_hidden_by_a_namesake(back_up):
    """In the result's dict only the last one of the two shows."""
    broken = _project("Same", uuid="u1", folder="same-u1", error=BOOM)
    fine = _project("Same", uuid="u2", folder="same-u2")
    client = _mock_client(_pulled(broken, fine), retries=(BOOM,) * 4)

    report = back_up(client)

    assert report.failures == ["personal/same-u1: project Same [u1]: network (RequestException)"]
    assert report.backed_up == ["personal/same-u2"]


def test_a_token_that_dies_in_a_retry_stops_the_account_and_keeps_what_was_retried(back_up):
    client = _mock_client(
        _pulled(_project("A", error=BOOM), _project("B", error=BOOM)),
        retries=(_repulled("A", CHAT), AuthError("token expired")),
    )

    report = back_up(client)

    assert report.failures == ["personal: token expired", CHAT_FAILURE, B_FAILED]
    assert report.backed_up == ["personal/a"]
    client.conversations.pull_standalone.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        *(
            OSError(code, "disk")
            for code in (
                errno.ENOSPC,
                errno.EDQUOT,
                errno.EROFS,
                errno.EIO,
                errno.EMFILE,
                errno.ENFILE,
                errno.EACCES,
                errno.ENAMETOOLONG,
            )
        ),
        MemoryError(),
        AuthError("token expired"),
        CloudflareChallengeError("blocked"),
        ForbiddenError("no"),
        ValueError("unreadable"),
    ],
    ids=repr,
)
def test_a_retry_stops_the_account_for_what_would_stop_the_client(back_up, error):
    """Compared with claude-client's own rule, so that an upgrade can't leave this one behind."""
    client = _mock_client(_pulled(_project("A", error=BOOM)), retries=(error,))

    back_up(client)

    assert client.conversations.pull_standalone.called is not stops_run(error)


def _answered(code: int) -> HTTPError:
    """claude.ai answered, with an error."""
    return HTTPError(f"HTTP Error {code}", 0, status(code))


@pytest.mark.parametrize("code", [404, 500])
def test_a_retried_project_that_gets_an_error_answer_is_pulled_once(back_up, code):
    client = _mock_client(_pulled(_project("A", error=BOOM)), retries=(_answered(code),))

    report = back_up(client)

    assert report.failures == [A_FAILED]
    assert _retries(client).call_count == 1


@pytest.mark.parametrize(
    "error",
    [DNSError("no such host"), Timeout("cut short", 28, status(200))],
    ids=["no answer", "answer cut short"],
)
def test_a_retried_project_waits_for_a_network_error(back_up, error):
    client = _mock_client(_pulled(_project("A", error=BOOM)), retries=(error, _repulled("A")))

    assert back_up(client).ok
    assert _retries(client).call_count == 2


def test_an_account_wide_server_error_is_still_tried_again(back_up):
    client = _mock_client(_answered(502), _pulled(_project("A")))

    assert back_up(client).ok
    assert client.projects.pull_all.call_count == 2


def test_a_refused_project_does_not_stop_the_other_retries(back_up):
    client = _mock_client(
        _pulled(_project("A", error=BOOM), _project("B", error=BOOM)),
        retries=(ForbiddenError("no"), _repulled("B")),
    )

    report = back_up(client)

    assert report.failures == [A_FAILED]
    assert report.backed_up == ["personal/b"]
    client.conversations.pull_standalone.assert_called_once()


def test_only_the_first_retried_project_waits_for_the_network(back_up):
    dns = DNSError("no such host")
    client = _mock_client(
        _pulled(_project("A", error=BOOM), _project("B", error=BOOM)),
        retries=(dns, _repulled("A"), dns),
    )

    report = back_up(client)

    assert report.failures == [B_FAILED]
    assert _retries(client).call_count == 3
    client.conversations.pull_standalone.assert_called_once()


def test_the_retry_log_says_the_reason_and_never_the_message(back_up, caplog):
    secret = RequestException("https://claude.ai/marker")
    client = _mock_client(
        _pulled(_project("A", error=secret), _project("B", error=secret)),
        retries=(secret, _repulled("A"), ValueError("marker")),
    )

    back_up(client)

    assert "a (network (RequestException))" in caplog.text
    assert "Retry of b failed: malformed (ValueError)" in caplog.text
    assert "marker" not in caplog.text


def test_what_is_unrendered_in_either_pull_is_kept_without_repeats(back_up):
    """Only the pull that renders a chat lists it; a project file is listed by both."""
    chat = Unrendered("chat-1", "plans-chat-1.md", UnrenderedPart.BLOCK, "widget", 1)
    sheet = Unrendered("file-1", "numbers.xlsx", UnrenderedPart.PROJECT_FILE, "blob", 1)
    client = _mock_client(
        _pulled(_project("A", unrendered=(chat, sheet), error=BOOM), deleted=("gone",)),
        retries=(_repulled("A", unrendered=(sheet,)),),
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


def _no_chat(org_id: str) -> NotSaved:
    return _failed(ItemKind.ORGANIZATION, org_id, org_id, FailureCause.LISTING_GONE, "no chat")


ORG_FAILURE = "personal: organization org-2: listing gone (no chat)"


def test_an_organization_that_every_pull_missed_is_one_failure(back_up):
    gone = _no_chat("org-2")
    client = _mock_client(
        _pulled(_project("A"), orgs=(gone,)),
        standalone=_pull_report({}, gone),
        memory=_pull_report({}, gone),
    )

    assert back_up(client).failures == [ORG_FAILURE]


@pytest.mark.parametrize("source", ["standalone", "memory"])
def test_an_organization_that_one_pull_missed_is_a_failure(back_up, source):
    client = _mock_client(**{source: _pull_report({}, _no_chat("org-2"))})

    assert back_up(client).failures == [ORG_FAILURE]


def test_missed_organizations_come_before_the_items(back_up):
    """The notification is cut at the end."""
    client = _mock_client(_pulled(_project("A", CHAT), orgs=(_no_chat("org-2"),)))

    assert back_up(client).failures == [ORG_FAILURE, CHAT_FAILURE]


def test_an_account_whose_organization_was_missed_is_not_called_empty(back_up, caplog):
    back_up(_mock_client(_pulled(orgs=(_no_chat("org-2"),))))

    assert "no projects found" not in caplog.text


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


@pytest.mark.parametrize("other", [["--no-commit"], ["--out", "elsewhere"]])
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


@patch("claude_web_backup.backup.init_logging")
@patch("claude_web_backup.backup.run_backup")
def test_the_removed_reconcile_flag_is_an_error(
    mock_run_backup, _mock_logging, monkeypatch, capsys
):
    monkeypatch.setattr(sys, "argv", ["claude-backup", "--reconcile"])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    assert "unrecognized arguments: --reconcile" in capsys.readouterr().err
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
