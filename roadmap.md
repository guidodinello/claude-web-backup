# Roadmap

- [x] **Standalone (non-project) chats** — done 2026-09-04, via two sequential PRs.
  `claude-client` #17 added `ConversationsResource.list_standalone()`/`pull_standalone()`,
  verified live against a previously-unwrapped endpoint
  (`GET /organizations/{org}/chat_conversations`) that lists every conversation in an org —
  project-scoped and standalone alike, distinguished by `project_uuid` — and fans out over
  every chat-capable org the same way `pull_all` does. This repo's PR then threaded it
  through `backup_account` into a new `{account}/conversations/` directory, reusing the
  existing `--prune`/`CLAUDE_BACKUP_PRUNE` opt-in. Also fixed a `--reconcile` landmine
  found before it shipped: the account-level sweep would have `rmtree`'d the new directory
  wholesale on its first run (absent from the project manifest, not in any keep-list) — now
  reserved from wholesale removal while still swept internally against its own manifest.
  First real run pulled all 403 standalone conversations on this account; a second run
  correctly reported them all "unchanged" via the incremental-pull manifest.
- [x] **Version history** — done 2026-08-17: `backup/` is its own git repo, committed nightly
  via `scripts/commit-backup.sh` (`ExecStartPost` in the systemd service) — one
  `--allow-empty` commit per run even when nothing changed, so history doubles as proof
  the backup ran. (Originally: plain mirror with no history; options were a git-committed
  mirror or dated snapshots.)
- [x] **Pruning** — done 2026-09-03: opt-in via `--prune`/`CLAUDE_BACKUP_PRUNE=1`, which
  threads `prune=True` into `claude-client`'s `pull_all` (manifest-based, fixed upstream in
  `edf0550`; tracked in `claude-client/docs/bugs/pull-never-prunes-deleted-items.md`). Since
  that mechanism only prunes entries recorded in a *previous* manifest — and the existing
  mirror had none — added a one-time `--reconcile` sweep (new code, this repo) to clean up
  pre-existing orphans by diffing disk against the manifests claude-client now writes. First
  real run found and removed 88 stale docs accumulated before manifests existed; 0 project
  dirs were orphaned. Off by default, gated on a fully successful pull, and recoverable via
  the mirror's git history (deletions land in that night's commit).
- [x] **Token auto-refresh** — won't do, decided 2026-09-04 after investigating four angles:
  1) Impersonating Claude Code's OAuth flow — ruled out: Anthropic explicitly bans using
     subscription OAuth tokens outside the official Claude Code client (server-side
     enforcement since 2026-01-09), and it authenticates to the wrong surface anyway
     (mints a Console API key for the Messages API, not a claude.ai web session).
  2) Scripting claude.ai's own login flow headlessly — same-surface auth, no ToS issue, but
     judged too much hassle (login challenge/Cloudflare to reproduce and maintain).
  3) Checked whether the session cookie has sliding/idle expiry — verified empirically that
     an authenticated request returns no `Set-Cookie` for `sessionKey` (only Cloudflare's
     unrelated `__cf_bm`). It's a fixed absolute TTL; the nightly backup's own traffic
     doesn't extend it.
  4) Piggybacking on an already-logged-in browser's cookie via extension APIs
     (`chrome.cookies`/`browser.cookies`, which can read `HttpOnly` cookies) — technically
     sound and ToS-clean, but this machine only has Firefox installed, and Firefox's
     unsigned/dev-mode WebExtensions are temporary (unloaded every restart unless
     submitted through Mozilla's signing process). Combined with needing a bridge to get
     the cookie out of the extension sandbox, this lands in the same effort bucket as (2).

  Staying with manual re-paste into `.env.backup` on the loud failure — happens once every
  few weeks, takes 30 seconds by hand. Revisit only if Anthropic ships an official
  personal-data-export API or Chrome becomes available on this machine.
- [x] **Revisit coupling with `claude-client`'s pull improvements** — done 2026-09-03,
  alongside the pruning upgrade (same `uv lock --upgrade-package claude-client` to `edf0550`).
  Confirmed via a manual run: the manifest-based incremental pull works as documented, and
  the semantic change is real — "web is source of truth" becomes "web is source of truth
  *when it changed*" (a local edit now survives unless `force=True`; `--force` isn't wired
  up in this repo yet, since nothing here needed it). The progress-bar consolidation is
  fixed upstream — see `claude-client/docs/bugs/pull-progress-bars-accumulate.md`. The richer
  per-account report (e.g. what was pruned), an upstream ask back then, arrived with the
  reports entry below.
- [x] **Surface and retry per-project pull failures** — done 2026-09-20, upstream +
  downstream: a real production failure (30s HTTP timeouts on 3 projects in one nightly
  run) turned out to be undiagnosable because `pull_all` swallowed the `RequestException`
  entirely — no log detail, no return value. Fixed in `claude-client` (`#24`): `pull_all`
  now returns `dict[str, ProjectPullResult]` (truthy on success, `.error` holds the
  exception), and the same "log the exception" fix was applied to the 3 other per-item
  `RequestException` sites it was missing from, plus the corrupt-manifest log in
  `_manifest.py`. This repo (`#14`) bumped the lock, added one bounded retry pass in
  `backup_account` for any project whose result carries an error (cheap thanks to the
  incremental pull — already-succeeded projects are a no-op on the retry), and fixed its
  own analogous silent-swallow in `_manifest_filenames` (fed `--reconcile`'s deletion-safety
  sweep with zero trail on a corrupt manifest).
- [x] **Read the client's reports, and commit partial runs** — done 2026-12-29, with the lock
  at `claude-client` `be702f7`. Every pull now lists what it could not save in `not_saved`,
  which replaced this repo's two workarounds (looking for failed images in the manifests, and
  memory statuses). One bad image now fails a run, and `ExecStartPost` only runs after exit 0,
  so `claude-backup` commits a failed run itself with `commit-backup.sh --partial`. Chosen over
  `ExecStopPost` and a wrapper script because the installed unit doesn't change: there's no
  `daemon-reload` to forget. Known limit: a killed process commits nothing until the next run.
- [x] **A night whose backup wasn't saved doesn't look fine** — done 2026-12-30. The commit and
  the mirror push are now part of the run, and a failure in either fails the night. This reopened
  two earlier decisions on purpose. *Best-effort commits:* with pruning on, git is what makes a
  deletion recoverable, so a commit that fails quietly every night can lose data for good. *The
  unit doesn't change:* only something outside Python can report that Python never started, so
  the unit now passes `--commit` and has an `ExecStopPost`, and this update does need a
  `daemon-reload`. Chosen over `OnFailure=`, which needs a second unit linked by hand and systemd
  251 to know what happened. Also new: a lock against two runs at once, and time limits for the
  push and the night.
- [x] **Remove `--reconcile`** — done 2026-12-30. The one-time sweep (#9) did its job in
  September, nothing else called it, and its safety check didn't do what the README said. Git
  has the code. `--prune` only deletes what a previous manifest lists, so leftovers that no
  manifest knows, for example after a manifest is reset, are now removed by hand.
- [x] **Incomplete answers are failures** — done 2026-12-30, with the lock at `claude-client`
  `754b375`. A listing that isn't a list, a chat without its messages or an organization without
  `capabilities` used to read as "empty", which could overwrite a good copy, or delete it with
  pruning on, while the night looked fine. This repo only had to report a skipped organization
  once: every pull lists it, and only the projects pull may remember it.
- [x] **Retry only the project that failed** — done 2026-12-30, with the lock at `claude-client`
  `26d28b4`. Before, one failed project made the run pull the whole account again and merge the
  two results, and the second pull could fail a project that had been fine. `client.scoped(org)
  .projects.pull` now pulls just that one, so the merge rules are gone.
- [x] **Three gaps in the backup commit** — done 2026-12-30. The machine's global git ignore
  file could keep backed-up files out of the history, so the backup's git now ignores the
  machine's settings (not for the commit's author, nor for the mirror push). A wrong
  `CLAUDE_BACKUP_DIR` was committed whole, so a folder must now be new or have the client's
  records of an account. A killed run's half written files are deleted before they're committed.
- [x] **Python 3.14 minimum** — done 2026-12-31, with the lock at `claude-client` `baa924c`, which
  names the organizations it couldn't read, refuses a list entry that isn't an object and no longer
  takes a disk error for a missing file. The bump itself rewrites nothing, but a file downloaded or
  a chat fetched again with a Unicode 16 letter in its name can get another file name than on 3.13.
- [x] **Folders that can't be read or removed** — done 2026-12-31, with the lock at `claude-client`
  `b06160b`. A folder that can't be listed is no longer taken for an empty one, and a prune never
  deletes a live item's files. What it can't remove stays in the manifest and fails the night. This
  repo only had to stop counting a deleted project whose folder stayed as backed up.
